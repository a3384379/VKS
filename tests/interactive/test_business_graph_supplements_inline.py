"""Import graph supplement Markdown directly in a tool request."""

from copy import deepcopy

import pytest

from sqlalchemy import func, select
from vks_api.business_graph_supplements import GraphSupplements
from vks_api.models import Analysis, Artifact, Entity, Release, Revision
from vks_api.service import DomainError

from tests.interactive import test_business_graphs
from tests.interactive.test_business_graph_authoring import writer
from tests.interactive.test_business_graph_supplements import current_gap, gap, manifest

materials = test_business_graphs.materials
pilot = test_business_graphs.pilot
use_test_data_directory = test_business_graphs.use_test_data_directory


def inline_token(pilot):
    token = pilot["service"].create_token(pilot["owner"], pilot["raw"]["project_id"], {
        "name": "inline writer",
        "scopes": ["knowledge:read", "knowledge:edit", "source:read", "source:import", "trace:read"],
    })
    return {"Authorization": f"Bearer {token['token']}"}


def workspace(pilot):
    pid = pilot["raw"]["project_id"]
    with pilot["service"].db() as s:
        counts = tuple(s.scalar(select(func.count()).select_from(model).where(model.project_id == pid))
                       for model in (Artifact, Release))
        return (*counts, s.get(Analysis, pilot["aid"]).selection_version)


def body(pilot, docs, *, key="inline-example", version=None):
    return {
        "analysis_set_id": pilot["aid"],
        "idempotency_key": key,
        "expected_selection_version": version,
        "documents": [{"filename": name, "markdown": markdown} for name, markdown in docs.items()],
    }


def submit(pilot, data, headers):
    return pilot["web"].post(pilot["prefix"] + "/supplements/inline", headers=headers, json=data)


def supplement(graph, gap_key, status):
    return manifest(graph["graph_key"], graph["release_id"], graph["release_no"], graph["menu"]["page_ref"]) + gap(
        gap_key, status,
    )


@pytest.mark.parametrize("catalogue_writes", [False, True])
def test_inline_markdown_updates_gap_and_reuses_committed_release(pilot, catalogue_writes):
    pilot["service"].catalogue_writes = catalogue_writes
    pid = pilot["raw"]["project_id"]
    counts_before = {}
    with pilot["service"].db() as session:
        counts_before["analyses"] = session.scalar(select(func.count()).select_from(Analysis).where(Analysis.project_id == pid))
    graph, pending = current_gap(pilot, "Visible question")
    auth = inline_token(pilot)
    before = workspace(pilot)
    markdown = supplement(graph, pending["key"], "待验证")
    data = body(pilot, {"example.md": markdown, "notes.md": "# 附注，仅作对账"}, version=before[-1])
    assert submit(pilot, data, writer(pilot)).status_code == 403
    assert workspace(pilot) == before

    saved = submit(pilot, data, auth)
    assert saved.status_code == 200, saved.text
    receipt = saved.json()["data"]
    link, = receipt["links"]
    assert receipt["linked_gaps"] == receipt["linked_files"] == 1
    assert link["gap_key"] == pending["key"] and link["status"] == "待验证"
    assert link["source_release_id"] == receipt["source_release_id"]
    with pilot["service"].db() as session:
        source = session.get(Release, receipt["source_release_id"])
        assert source.storage_format == ("state_root" if catalogue_writes else "legacy_manifest")
        assert session.scalar(select(func.count()).select_from(Analysis).where(Analysis.project_id == pid)) == (
            counts_before["analyses"] + (0 if catalogue_writes else 1)
        )
    assert [row["filename"] for row in receipt["unmatched"]] == ["notes.md"]
    _, updated = current_gap(pilot, pending["question"])
    assert updated["status"] == "待验证"

    after = workspace(pilot)
    assert after[0] > before[0] and after[1:] == (before[1] + 1, before[2] + 1)
    assert submit(pilot, data, auth).json()["data"] == receipt
    assert workspace(pilot) == after
    repeated = submit(pilot, body(pilot, {"renamed-input.md": markdown}, key="same-content", version=after[-1]), auth)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["data"]["links"] == [link]
    assert workspace(pilot) == after
    changed = body(pilot, {"example.md": supplement(graph, pending["key"], "已核实")}, version=before[-1])
    assert submit(pilot, changed, auth).json()["error"]["code"] == "VKS_IDEMPOTENCY_CONFLICT"
    assert workspace(pilot) == after

    newer = submit(pilot, {**changed, "idempotency_key": "second", "expected_selection_version": after[-1]}, auth)
    assert newer.status_code == 200, newer.text
    current, = newer.json()["data"]["links"]
    assert current["status"] == "待补资料"
    assert current["document_id"] == link["document_id"]
    assert current["document_revision_id"] != link["document_revision_id"]
    with pilot["service"].db() as session:
        assert session.get(Revision, current["section_revision_id"]).entity_id == session.get(
            Revision, link["section_revision_id"],
        ).entity_id
        assert session.scalar(select(func.count()).select_from(Entity).where(
            Entity.project_id == pid, Entity.stable_key == "material.graph-supplements",
        )) == 1
    catalog = pilot["web"].get(f"/api/v3/projects/{pid}/interactive/catalog", headers=auth, params={
        "analysis_set_id": pilot["aid"], "separate_graph_material": True,
    }).json()["data"]
    assert current["document_id"] not in {row["id"] for row in catalog["documents"]}
    assert [row["revision_id"] for row in catalog["graph_documents"]] == [current["document_revision_id"]]
    assert submit(pilot, data, auth).json()["data"]["linked_gaps"] == 0
    assert current_gap(pilot, pending["question"])[1]["status"] == "待补资料"


def test_inline_preflight_rejects_invalid_duplicate_and_stale_without_writing(pilot):
    graph, pending = current_gap(pilot, "Visible question")
    valid = supplement(graph, pending["key"], "待补资料")
    auth = inline_token(pilot)
    before = workspace(pilot)
    cases = [
        (body(pilot, {"unrelated.md": "# 目录"}), 422),
        (body(pilot, {"unknown.md": supplement(graph, "f" * 64, "已核实")}), 422),
        (body(pilot, {"conflict-a.md": valid, "conflict-b.md": valid}), 422),
        (body(pilot, {"same.md": valid, "Same.MD": valid}), 422),
        (body(pilot, {"bad.md": "\x00"}), 422),
        (body(pilot, {"oversized.md": "字" * 750_000}), 413),
        (body(pilot, {"stale.md": valid}, version=before[-1] + 1), 412),
    ]
    for data, expected in cases:
        reply = submit(pilot, data, auth)
        assert reply.status_code == expected, reply.text
        assert workspace(pilot) == before


def test_retry_resumes_published_material_after_binding_failure(pilot, monkeypatch):
    graph, pending = current_gap(pilot, "Visible question")
    auth = inline_token(pilot)
    before = workspace(pilot)
    data = body(pilot, {"resume.md": supplement(graph, pending["key"], "已核实")})

    def unavailable(self, actor, pid, payload, **_):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "暂时无法保存关联", 503)

    with monkeypatch.context() as patch:
        patch.setattr(GraphSupplements, "bind", unavailable)
        assert submit(pilot, data, auth).status_code == 503
    committed = workspace(pilot)
    assert committed[1:] == (before[1] + 1, before[2] + 1)
    assert current_gap(pilot, pending["question"])[1]["status"] == "未补资料"
    after = submit(pilot, data, auth)
    assert after.status_code == 200, after.text
    assert after.json()["data"]["linked_gaps"] == 1
    assert workspace(pilot) == committed


def test_inline_batch_size_matches_normal_company_import(pilot):
    count = 86
    raw = deepcopy(pilot["raw"])
    visible = next(item for item in raw["gaps"] if item["question"] == "Visible question")
    raw["gaps"] = [{**visible, "question": f"待核实事项 {number}"} for number in range(count)]
    test_business_graphs.private_json(pilot["path"], raw)
    overview = test_business_graphs.project_get(pilot, "gaps/overview").json()["data"]
    graph, = overview["modules"]
    assert len(graph["gaps"]) == count
    entries = {
        f"module-input-{number}.md": supplement(graph, item["key"], "待验证")
        for number, item in enumerate(graph["gaps"])
    }
    auth = inline_token(pilot)
    for key, documents in [("batch1", entries), ("batch2", {name: text + "\n补充资料。" for name, text in entries.items()})]:
        result = submit(pilot, body(pilot, documents, key=key), auth)
        assert result.status_code == 200, result.text
        detail = result.json()["data"]
        assert detail["linked_files"] == detail["linked_gaps"] == count and detail["unmatched"] == []
