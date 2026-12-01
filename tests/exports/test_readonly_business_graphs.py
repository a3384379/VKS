"""Offline graph exports use the exact selected prototype and evidence closure."""

import json
from copy import deepcopy

import pytest
from vks_api import readonly_export
from vks_api.business_graph_supplements import GraphSupplements
from vks_api.business_graphs import BusinessGraphService
from vks_api.materials import RestoreMaterialVersion
from vks_api.models import Artifact, Entity, Revision, uid
from vks_api.reading import ReadingService
from vks_api.service import DomainError

from tests.interactive import test_business_graph_supplements, test_business_graphs, test_materials
from tests.interactive.test_business_graph_authoring import writer

materials = test_materials.materials
pilot = test_business_graphs.pilot
impact_sidecar = test_business_graphs.impact_sidecar


@pytest.fixture(autouse=True)
def private_graph_directory(monkeypatch):
    monkeypatch.delenv("VKS_BUSINESS_GRAPH_DIR", raising=False)


def register(pilot, *graphs):
    path = pilot["path"].parent / "projects" / f"{pilot['raw']['project_id']}.json"
    test_business_graphs.private_json(path, {
        "schema_version": 1,
        "project_id": pilot["raw"]["project_id"],
        "menus": [{
            "graph_key": graph["graph_key"],
            "menu": graph["menu"],
            "source_release_id": graph["release_id"],
        } for graph in graphs],
    })


def projected(pilot, *, actor=None, release=None, linked=False, document_ids=None):
    service, pid = pilot["service"], pilot["raw"]["project_id"]
    actor = actor or pilot["owner"]
    with ReadingService(service).db() as s:
        caps = {
            "allowed_source": service._can(s, actor, pid, "source:read"),
            "allowed_confidential": service._can(s, actor, pid, "source:read"),
            "allowed_trace": service._can(s, actor, pid, "trace:read"),
        }
        return readonly_export.projection(
            service, s, actor, pid, release or pilot["raw"]["release_id"], caps,
            document_ids=document_ids, include_linked_graphs=linked,
        )


def test_offline_graph_contains_only_exported_prototypes_evidence_and_impacts(pilot, impact_sidecar):
    source, target, _, _, _ = impact_sidecar
    register(pilot, source, target)
    full, included, _ = projected(pilot)
    graphs = {row["graph_key"]: row for row in full["business_graphs"]}
    assert set(graphs) == {"example", "affected-report"}
    assert graphs["example"]["scenarios"][0]["impacts"][0]["target_graph_key"] == "affected-report"
    assert graphs["example"]["scenarios"][0]["impacts"][0]["target_scenario_key"] == "normal"
    assert graphs["example"]["menu"]["route"] == "/"
    for graph in graphs.values():
        for scene in graph["scenarios"]:
            for ref in scene["evidence"]:
                assert {ref["document_revision_id"], ref["section_revision_id"]} <= set(included["_export_revision_ids"])
            for ref in [graph["menu"], *(ref for module in scene["modules"] for ref in module["prototype_refs"])]:
                assert ref["package_id"] in {item["id"] for item in full["prototypes"]}
                assert {"package_key", "page_ref", "binding_id"}.isdisjoint(ref)
    token = pilot["limited"]["Authorization"].removeprefix("Bearer ")
    viewer = pilot["service"].authenticate(token, "token")
    restricted, deps, _ = projected(pilot, actor=viewer)
    [visible] = restricted["business_graphs"]
    assert visible["graph_key"] == "example"
    [scene] = visible["scenarios"]
    assert scene["main_path"] == ["start"]
    assert [ref["key"] for ref in scene["evidence"]] == ["public"]
    assert scene["impacts"] == [] and scene["data_objects"][0]["correlation_keys"] == []
    assert [gap["question"] for gap in scene["gaps"]] == ["Visible question"]
    assert len(scene["modules"][0]["prototype_refs"]) == 1
    assert source["evidence"][1]["section_revision_id"] not in deps["_export_revision_ids"]
    serialized = json.dumps(restricted["business_graphs"])
    for private_value in ("Hidden service", "private_scenario", "secret identifier", "Projected metric"):
        assert private_value not in serialized

    service = pilot["service"]
    with service.db() as s:
        document = s.get(Revision, source["evidence"][0]["document_revision_id"])
        logical = s.get(Entity, document.entity_id)
        public_id = logical.id
    docs_only, _, _ = projected(pilot, document_ids=[public_id])
    assert "business_graphs" not in docs_only


def test_linked_current_export_requires_unchanged_exact_prototype_and_evidence(pilot, materials):
    graph = pilot["raw"]
    register(pilot, graph)
    _, service, owner, manager, _ = materials
    pid, aid = graph["project_id"], pilot["aid"]
    same = pilot["other_release"]
    assert "business_graphs" not in projected(pilot, release=same["id"])[0]
    current, _, _ = projected(pilot, release=same["id"], linked=True)
    [visible] = current["business_graphs"]
    assert visible["release_no"] != same["release_no"]
    assert visible["title"] == graph["title"]

    future = manager.checkpoint(owner, pid, aid, "A future graph source", uid())
    future_graph = {
        **graph, "release_id": future["id"], "manifest_sha256": future["manifest_sha256"],
        "title": "Graph saved later",
    }
    future_path = pilot["path"].parent / "releases" / future["id"] / "example.json"
    future_path.parent.mkdir(mode=0o700, parents=True)
    test_business_graphs.private_json(future_path, future_graph)
    assert projected(pilot, release=same["id"], linked=True)[0]["business_graphs"] == [visible]

    with service.db() as s:
        public = s.get(Revision, graph["evidence"][0]["document_revision_id"])
        document_package = public.metadata_json["material_package_id"]
    different_document = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# Public sample\n\nChanged material.",
        package_id=document_package, filename="public.md",
    )
    test_materials.activate(service, owner, manager, pid, aid, [different_document])
    after_edit = manager.checkpoint(owner, pid, aid, "Current edited evidence", uid())
    assert "business_graphs" not in projected(pilot, release=after_edit["id"], linked=True)[0]

    # Restore the exact earlier documents, then replace the prototype with a
    # distinct artifact using the same package and root route.
    restored = manager.restore(
        owner, pid, RestoreMaterialVersion(analysis_set_id=aid, release_id=same["id"]),
        str(test_materials.selected(service, owner, pid, aid)["selection_version"]), uid(),
    )
    aid = restored["analysis_set_id"]
    changed_menu = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", "<title>Changed menu</title>",
        package_id=graph["menu"]["package_key"],
    )
    test_materials.activate(service, owner, manager, pid, aid, [changed_menu])
    after_prototype = manager.checkpoint(owner, pid, aid, "Current updated prototype", uid())
    assert "business_graphs" not in projected(pilot, release=after_prototype["id"], linked=True)[0]


def test_graph_gap_coverage_is_applied_only_with_the_exact_exported_supplement(pilot):
    raw = pilot["raw"]
    graph, pending = test_business_graph_supplements.current_gap(pilot, "Visible question")
    register(pilot, raw)
    answer = "审核通过后回写同一条原任务记录。"
    source = test_business_graph_supplements.supplement_release(pilot, {
        "answer.md": (
            test_business_graph_supplements.manifest(
                graph["graph_key"], graph["release_id"], graph["release_no"], graph["menu"]["page_ref"],
            )
            + test_business_graph_supplements.gap(pending["key"], "待验证").replace("人工记录，保留待验证。", answer)
        ),
    })
    response = pilot["web"].post(pilot["prefix"] + "/supplements", headers=writer(pilot), json={
        "source_release_id": source["id"], "filenames": ["answer.md"],
    })
    assert response.status_code == 200, response.text
    service, owner, pid = pilot["service"], pilot["owner"], raw["project_id"]
    assessments = GraphSupplements(BusinessGraphService(service))
    [work] = assessments.coverage_work(owner, pid, release_id=graph["release_id"], graph_key="example")
    assert assessments.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "书面证据覆盖了回写条件", "quote": answer,
    }}) == 1

    known, _, _ = projected(pilot, release=source["id"], linked=True)
    old, _, _ = projected(pilot)
    assert pending["key"] not in {gap["key"] for gap in known["business_graphs"][0]["scenarios"][0]["gaps"]}
    [gap] = [
        gap for gap in old["business_graphs"][0]["scenarios"][0]["gaps"] if gap["key"] == pending["key"]
    ]
    assert gap["status"] == "未补资料"


def test_job_discards_graph_changes_while_building(pilot, monkeypatch):
    service, owner, graph = pilot["service"], pilot["owner"], pilot["raw"]

    def changed_during_index(*_):
        changed = deepcopy(graph)
        changed["title"] = "Changed in flight"
        test_business_graphs.private_json(pilot["path"], changed)
        return {"chunks": []}

    monkeypatch.setattr(readonly_export, "studio_local_index", changed_during_index)
    job = service.export(owner, graph["project_id"], {
        "release_id": graph["release_id"], "format": "readonly_html", "include_source": False, "local_vectors": True,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(owner, job["id"])
    assert result["state"] == "failed"
    assert result["error"]["code"] == "VKS_VERSION_CONFLICT"


def test_job_restricts_download_when_graph_evidence_permission_changes(pilot, monkeypatch):
    service, owner, graph = pilot["service"], pilot["owner"], pilot["raw"]
    monkeypatch.setattr(readonly_export, "studio_local_index", lambda *_: {"chunks": []})
    publisher = service.create_token(owner, graph["project_id"], {
        "name": "readonly graph publisher", "scopes": ["knowledge:export", "knowledge:read"],
    })
    actor = service.authenticate(publisher["token"], "token")
    job = service.export(actor, graph["project_id"], {
        "release_id": graph["release_id"], "format": "readonly_html", "include_source": False, "local_vectors": True,
    }, uid())
    service.process_job(job["id"])
    result = service.get_job(actor, job["id"])
    assert result["state"] == "succeeded", result
    source_id = graph["evidence"][0]["section_revision_id"]
    with service.db() as s:
        s.get(Artifact, s.get(Revision, source_id).artifact_id).sensitivity = "confidential"
    with pytest.raises(DomainError) as error:
        service.download_export(actor, graph["project_id"], job["id"])
    assert error.value.code == "VKS_FORBIDDEN"
