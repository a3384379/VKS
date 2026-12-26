"""Supplement descendants belong to the original, authorized question only."""

from types import SimpleNamespace

from vks_api.business_graph_supplements import GraphSupplements
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_review_supplements import _same_target, _unique_slot
from vks_api.models import Entity, Revision

from tests.versioning import test_gap_incremental as fixtures
from tests.versioning.test_gap_incremental import ANSWER, data, template, two

x, auto, materials, pilot = (
    fixtures.x,
    fixtures.auto,
    fixtures.materials,
    fixtures.pilot,
)


def test_registered_identity_needs_unique_handle_and_location():
    def menu(ref, route="/orders", frames=("work",), package="suite"):
        return SimpleNamespace(
            package={"package_key": package},
            page={
                "route": route,
                "frame_path": list(frames),
                "page_ref": ref,
            },
        )

    old = _unique_slot([menu("old")], "old")
    assert old and _unique_slot([menu("current")], "current") == old
    assert not _unique_slot([menu("old"), menu("other")], "old")
    assert not _unique_slot([menu("old"), menu("old", route="/other")], "old")
    assert not _unique_slot([menu("old")], "absent")
    for row in [menu("old", route="/other"), menu("old", frames=()), menu("old", package="other")]:
        assert _unique_slot([row], "old") != old


def test_target_scope_may_gain_evidence_but_never_replace_a_business_condition():
    prior = ("question", "suite", "old", {"action": "生成通知", "knowledge": [{"text": "仅处理成功的申请"}]})
    fresh = (
        "question",
        "suite",
        "new",
        {"action": "生成通知", "knowledge": [{"text": "仅处理成功的申请"}, {"text": "留存记录"}]},
    )
    assert _same_target(prior, fresh)
    assert not _same_target(fresh, prior)
    for changed in [
        ("other", *fresh[1:]),
        ("question", "other", *fresh[2:]),
        (*fresh[:3], {**fresh[3], "action": "删除通知"}),
        (*fresh[:3], {**fresh[3], "terminal_steps": ["other"]}),
        (*fresh[:3], {**fresh[3], "knowledge": [{"text": "所有申请"}]}),
    ]:
        assert not _same_target(prior, changed)


@fixtures.pytestmark
def test_direct_header_uses_only_equivalent_subtree_and_rechecks_visibility(x, monkeypatch):
    target = reattach_header(x)
    original = GraphSupplements._may_send

    def may_send(s, pid, row, allow_source):
        if row.name == "其他约束":
            return False
        return original(s, pid, row, allow_source)

    with monkeypatch.context() as scoped:
        scoped.setattr(GraphSupplements, "_may_send", staticmethod(may_send))
        refused = x.review(gap_ids=[target])
        assert refused.status_code in (403, 412), refused.text
        assert not x.calls
    data(x.review(gap_ids=[target]))
    assert len(x.calls) == 1
    text = "\n".join(x.calls[0][0]["excerpts"])
    assert text.count(ANSWER) == 1 and "只在原交易超时后核对" in text and "退款后短信通知用户" not in text
    assert x.read()["status"] == "已核实"


def reattach_header(x, *, change_path=False, child=False):
    two(x)
    sup = GraphSupplements(BusinessGraphService(x.s))
    result = template(x, [(0, ANSWER + "\n\n#### 其他约束\n只在原交易超时后核对。")], "first")
    first = result["links"][0]
    with x.s.db() as s:
        old = sup._store(x.pid, s).links[0]
    template(x, [(1, "退款后短信通知用户。")], "second")
    with x.s.db() as s:
        store = sup._store(x.pid, s)
        active = next(r for r in store.links if r.gap_key == old.gap_key)
        assert active.document_revision_id != old.document_revision_id
        store.links = [old if r.gap_key == old.gap_key else r for r in store.links]
        assert sup._publish_index(s, x.o, x.pid, store)
        section = s.get(Revision, str(active.section_revision_id))
        if child:
            doc = s.get(Revision, str(active.document_revision_id))
            ordered, _ = sup._sections(s, x.o, x.pid, {}, s.get(Entity, doc.entity_id), doc)
            section = next(r for r in ordered if r.name == "其他约束")

    def attach(g):
        if change_path:
            next(t for t in g["transitions"] if t["key"] == "finish").update(
                kind="conditional", condition="审批退款失败后", outcome="拒绝继续回查"
            )
        g["evidence"].append(
            {
                "key": "support",
                "claim": "该问题的补充依据",
                "document_revision_id": str(active.document_revision_id),
                "section_revision_id": section.id,
                "content_sha256": section.content_sha256,
            }
        )
        g["gaps"][0]["evidence_keys"].append("support")

    x.change(x.snapshot("header"), attach)
    target = x.read()["gap_id"]
    assert first["gap_key"] == x.read()["key"]
    return target


@fixtures.pytestmark
def test_relocation_requires_same_incident_paths(x):
    target = reattach_header(x, change_path=True)
    assert x.review(gap_ids=[target]).status_code == 412
    assert not x.calls


@fixtures.pytestmark
def test_pending_descendant_is_only_context(x):
    two(x)
    template(x, [(0, "请去分支系统逐笔核对。\n\n#### 现场待核对\n\n##### 方案\n" + ANSWER)], "first")
    x.review(gap_ids=[x.read()["gap_id"]])
    assert x.read()["status"] != "已核实"
    assert len(x.calls) == 1
    sent = x.calls[0][0]
    assert any(ANSWER in sent["excerpts"][int(ch[1:]) - 1] for ch in sent["context_only"])


@fixtures.pytestmark
def test_another_questions_child_cannot_become_direct_proof(x):
    two(x)
    template(x, [(1, ANSWER)], "first")
    sup = GraphSupplements(BusinessGraphService(x.s))
    with x.s.db() as s:
        active = sup._store(x.pid, s).links[0]
        doc = s.get(Revision, str(active.document_revision_id))
        order, _ = sup._sections(s, x.o, x.pid, {doc.entity_id: doc.id}, s.get(Entity, doc.entity_id), doc)
        child = next(i for i in order if ANSWER in i.content)

    def attach(g):
        g["evidence"].append(
            {
                "key": "support",
                "claim": ANSWER,
                "document_revision_id": str(active.document_revision_id),
                "section_revision_id": str(child.id),
                "content_sha256": child.content_sha256,
            }
        )
        g["gaps"][0]["evidence_keys"].append("support")

    x.change(x.snapshot("header"), attach)
    x.review(gap_ids=[x.read()["gap_id"]])
    assert x.read()["status"] != "已核实"
    assert len(x.calls) == 1


def test_legacy_coverage_never_truncates_or_skips_a_child():
    def row(n, content, path):
        return SimpleNamespace(
            id=str(n), name=path[-1], content=content, metadata_json={"heading_path": path}, content_sha256=str(n) * 64
        )

    sup = GraphSupplements.__new__(GraphSupplements)
    header = row(0, "## 核对", ["核对"])
    tree = [header, row(1, ANSWER, ["核对", "依据"]), row(2, "需要复查本次的处理结果", ["核对", "待验证"])]
    assert sup._coverage_tree(tree, header, lambda _: True)[2] == ["C2"]
    assert not sup._coverage_tree(tree, header, lambda r: r.id != "2")[0]
    tree.append(row(3, "文" * 50000, ["核对", "长章"]))
    assert not sup._coverage_tree(tree, header, lambda _: True)[0]


def test_append_only_annotations_on_conditional_paths_are_for_a_new_review_only():
    def subject(annotations, outcome="扣款完成"):
        return (
            "question",
            "suite",
            "menu",
            {
                "action": "核对结果",
                "paths": [
                    {
                        "source": {"knowledge": annotations},
                        "transition": {"outcome": outcome},
                        "destination": {"action": "登记状态"},
                    }
                ],
            },
        )

    assert _same_target(subject([]), subject(["增加依据"]))
    assert not _same_target(subject(["仅成功时通知"]), subject(["所有订单均通知"]))
    assert not _same_target(subject([]), subject(["增加依据"], "扣款失败"))


def test_context_chapters_cannot_act_as_counterevidence_or_legacy_support():
    from vks_api.business_graph_supplements import supported_answer
    from vks_api.graph_gap_rules import rejection
    from vks_api.graph_review_citations import proof_passages

    answer = "超时后通过渠道流水号回查原单的交易结果。"
    contrary = "超时后禁止通过渠道流水号回查原单的交易结果。"
    item = {"excerpts": [answer, contrary, "保留章节索引"], "context_only": ["C2"]}
    question = "超时后如何回查交易结果？"
    assert rejection(question, [answer], passages=item["excerpts"]) == "conflict"
    assert proof_passages(item) == [answer, "", "保留章节索引"]
    assert supported_answer(question, "", answer, item["excerpts"], ["C2"])
    assert not supported_answer(question, "", contrary, item["excerpts"], ["C2"])
    other = "该项目短信同步时点为每日09:30。"
    assert not supported_answer("报表何时同步？", "待补该项目报表同步时点。", other, [other], [])


def test_receipt_cannot_reuse_context_only_support(monkeypatch):
    from vks_api import assessment_diagnostics
    from vks_api.maintenance_evidence import eligible_citations

    built = SimpleNamespace(items=[1, 2], material={"context_only": ["C2"]})
    monkeypatch.setattr(assessment_diagnostics, "_selected_quotes", lambda record: record)
    assert eligible_citations([[ANSWER], []], built)
    assert not eligible_citations([[], [ANSWER]], built)
    assert not eligible_citations([[ANSWER]], built)


@fixtures.pytestmark
def test_direct_child_recovers_sibling_at_the_same_question(x):
    target = reattach_header(x, child=True)
    data(x.review(gap_ids=[target]))
    assert len(x.calls) == 1
    text = "\n".join(x.calls[0][0]["excerpts"])
    assert text.count(ANSWER) == text.count("只在原交易超时后核对") == 1
    assert "退款后短信通知用户" not in text
    assert x.read()["status"] == "已核实"
