"""A locally stored supplement receipt cannot skip current business or visibility checks."""

from copy import deepcopy

from vks_api.business_graph_supplements import GraphSupplements, _coverage_status
from vks_api.business_graphs import BusinessGraphService
from vks_api.models import Artifact, Revision

from tests.interactive import test_business_graph_supplements as fixtures
from tests.interactive.test_business_graph_authoring import writer
from tests.interactive.test_business_graphs import private_json, project_get

materials, pilot, use_test_data_directory = fixtures.materials, fixtures.pilot, fixtures.use_test_data_directory


def _answer(pilot):
    graph, pending = fixtures.current_gap(pilot, "Visible question")
    release_id = graph["release_id"]
    answer = "Visible question requires writing back to the original payment after approval。审核通过后必须回写原实收单。"
    source = fixtures.supplement_release(pilot, {
        "answer.md": fixtures.manifest("example", release_id, graph["release_no"], graph["menu"]["page_ref"])
        + fixtures.gap(pending["key"], "待验证").replace("人工记录，保留待验证。", answer),
    })
    response = pilot["web"].post(pilot["prefix"] + "/supplements", headers=writer(pilot), json={
        "source_release_id": source["id"], "filenames": ["answer.md"],
    })
    assert response.is_success, response.text
    assessments = GraphSupplements(BusinessGraphService(pilot["service"]))
    owner, pid = pilot["owner"], pilot["raw"]["project_id"]
    [work] = assessments.coverage_work(owner, pid, release_id=release_id, graph_key="example")
    assert assessments.save_coverage(owner, pid, [work], {work.key: {
        "sufficient": True, "reason": "已说明回写条件", "quote": answer,
    }}) == 1
    assert _coverage_status(work.ref.model_copy(update={"status": "已核实"}), None) != "已核实"
    return assessments, work


def _statuses(pilot, key, actor="full"):
    graph = project_get(pilot, "gaps/overview", actor=actor).json()["data"]
    detail = project_get(pilot, "example/scenarios/normal", actor=actor).json()["data"]
    [link] = project_get(pilot, "example/supplements", actor=actor).json()["data"]["links"]
    return (
        next(g["status"] for module in graph["modules"] for g in module["gaps"] if g["key"] == key),
        next(g["status"] for g in detail["gaps"] if g["key"] == key),
        link["status"],
    )


def test_saved_quote_cannot_override_a_changed_target_or_trigger_duplicate_work(pilot):
    assessments, work = _answer(pilot)
    pid, owner = pilot["raw"]["project_id"], pilot["owner"]
    path = assessments._coverage_path(pid, work.ref)
    original = path.read_bytes()
    assert _statuses(pilot, work.ref.gap_key) == ("已核实",) * 3
    changed = deepcopy(pilot["raw"])
    changed["scenarios"][0]["applicability"] = "审核通过后禁止回写原实收单。"
    private_json(pilot["path"], changed)
    assert _statuses(pilot, work.ref.gap_key) == ("待验证",) * 3
    assert assessments.coverage_work(owner, pid, release_id=changed["release_id"]) == []
    private_json(pilot["path"], pilot["raw"])
    assert _statuses(pilot, work.ref.gap_key) == ("已核实",) * 3
    assert path.read_bytes() == original


def test_omitted_conditional_branch_evidence_cannot_promote_a_visible_quote(pilot):
    graph = deepcopy(pilot["raw"])
    graph["transitions"][0]["kind"] = "conditional"
    private_json(pilot["path"], graph)
    with pilot["service"].db() as s:
        rid = next(ref["section_revision_id"] for ref in graph["evidence"] if ref["key"] == "private")
        aid = s.get(Revision, rid).artifact_id
        s.get(Artifact, aid).sensitivity = "normal"
    _, work = _answer(pilot)
    assert work.target["paths"]
    with pilot["service"].db() as s:
        s.get(Artifact, aid).sensitivity = "confidential"
    assert _statuses(pilot, work.ref.gap_key) == ("已核实",) * 3
    assert _statuses(pilot, work.ref.gap_key, "limited") == ("待验证",) * 3
    assert _statuses(pilot, work.ref.gap_key) == ("已核实",) * 3
