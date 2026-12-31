"""Synthetic checks of citation-only recovery. No project data or models."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from vks_api.association_recovery import (
    _complete,
    _scope,
    _witness,
    check_copy,
    citation_groups,
    ordered_sources,
    public_mapping,
)
from vks_api.documents import DocumentService
from vks_api.models import Entity, Revision
from vks_api.service import DomainError

_GROUPS = [["a", "a2", "a3"], ["b", "b2"]]
_IDS = ["a", "b", "a2", "a3", "b2"]
_BODY = "应按规定借阅。[1]\n\n每人至多借 2 本。[2]"


def _point(groups, ids):
    return SimpleNamespace(metadata_json={
        "citation_groups": groups, "citation_revision_ids": ids, "citation_recovery": "private-digest",
    })


def _visible(ids):
    return [{"revision_id": rid} for rid in ids]


def test_group_heads_keep_legacy_numbers_and_exclude_supplements():
    groups = deepcopy(_GROUPS)
    assert ordered_sources(groups) == _IDS
    assert groups == _GROUPS
    point = _point(groups, _IDS)
    visible = [*_IDS, "supplement"]
    assert citation_groups(point, iter(visible)) == _GROUPS
    assert public_mapping(point, _visible(visible)) == {"citation_groups": _GROUPS, "recovery": True}
    del point.metadata_json["citation_recovery"]
    assert public_mapping(point, _visible(visible)) == {"citation_groups": _GROUPS, "recovery": False}


@pytest.mark.parametrize("visible", [
    [], ["a", "b"], _IDS[:-1], ["a", "b", "a2", "b2"],
    ["b", "a", "a2", "a3", "b2"], ["a", "b", "a3", "a2", "b2"],
    ["a", "b", "a2", "a3", "supplement"], ["a", "b", "a2", "a3", "a3"],
])
def test_partial_visibility_or_selection_drift_discloses_no_group_metadata(visible):
    point = _point(_GROUPS, _IDS)
    assert citation_groups(point, visible) is None
    assert public_mapping(point, _visible(visible)) == {}


@pytest.mark.parametrize(("groups", "ids"), [
    (None, []), ([], []), (["a"], ["a"]), ([[]], []), ([[""]], [""]), ([[3]], [3]),
    ([["a", "a"]], ["a", "a"]), ([["a", "x"], ["b", "x"]], ["a", "b", "x", "x"]),
    ([["a", "b"], ["b"]], ["a", "b", "b"]), (_GROUPS, _IDS[::-1]),
])
def test_malformed_overlapping_or_reordered_stored_groups_are_withheld(groups, ids):
    point = _point(groups, ids)
    assert citation_groups(point, ids) is None
    assert public_mapping(point, _visible(ids)) == {}


@pytest.mark.parametrize("suffix", [
    "", "未提交表单。[3]", "样例 rows[2]。", "表达式 Y[2]×N。", "数量[2]×单价。",
    "`[2]`", "```\n已借阅。[2]\n```", "[2](reference.md)", "## 规则 [2]",
    "[2]", "## 参考资料\n\n出处。[2]", "示例列表[2][ref]\n\n[ref]: /manual",
])
def test_coverage_needs_actual_body_citations_not_indices_links_or_orphans(suffix):
    assert not _complete("借阅应先登记。[1]\n\n" + suffix, 2)


def test_every_original_number_is_required_and_extra_numbers_fail_closed():
    assert _complete(_BODY, 2)
    assert _complete("读取 rows[2]。\n\n" + _BODY + "登记。[1]", 2)
    assert not _complete(_BODY, 0)
    assert not _complete(_BODY + "另见。[3]", 2)
    assert not _complete(_BODY + "数组 rows[0]。", 2)


def _copy():
    return {
        "original": SimpleNamespace(name="借书", content=_BODY),
        "point": SimpleNamespace(title="借书", summary=_BODY),
        "generation": {"citation_groups": deepcopy(_GROUPS)},
        "sections": list(_IDS), "groups": deepcopy(_GROUPS),
    }


def test_copy_accepts_only_an_unchanged_original_and_the_exact_ordered_mapping():
    data = _copy()
    check_copy(**data)
    assert data == _copy()


@pytest.mark.parametrize("change", [
    "missing", "rename", "edit", "whitespace", "order", "group-boundary", "cross-group", "missing-number",
])
def test_copy_rejection_does_not_include_material_or_revision_ids(change):
    data = _copy()
    if change == "missing":
        data["original"] = None
    elif change == "rename":
        data["point"].title += "。"
    elif change == "edit":
        data["point"].summary = _BODY.replace("2 本", "3 本")
    elif change == "whitespace":
        data["point"].summary = _BODY.replace("\n\n", "\n")
    elif change == "order":
        data["sections"][2:4] = ["a3", "a2"]
    elif change == "group-boundary":
        # Same flattened revision order, different meaning for each citation.
        data["groups"] = [["a", "a2"], ["b", "a3", "b2"]]
        assert ordered_sources(data["groups"]) == data["sections"]
    elif change == "cross-group":
        data["groups"] = data["generation"]["citation_groups"] = [["a", "x"], ["b", "x"]]
        data["sections"] = ordered_sources(data["groups"])
    else:
        data["point"].summary = data["original"].content = _BODY.replace("[2]", "items[2]")
    with pytest.raises(DomainError) as error:
        check_copy(**data)
    assert error.value.code == "VKS_EVIDENCE_STALE" and error.value.status == 422
    assert error.value.details == {"reason": "citation_mismatch", "reason_code": "citation_mismatch"}


def _row(rid, path, body):
    name = path[-1]
    return SimpleNamespace(
        id=rid, name=name, entity_id="entity-" + rid, project_id="p", artifact_id="old-artifact",
        content=f"{'#' * len(path)} {name}\n\n{body}", metadata_json={"heading_path": path, "document_key": "manual"},
    )


def test_inherited_title_number_needs_its_own_siblings_and_new_container_is_reported():
    prior = ["手册", "2.1 借书"]
    rows = [_row("a", prior, ""), _row("b", ["手册", "2.2 还书"], "")]
    assert _scope(prior, ["手册", "借书"], rows) == ""
    assert _scope(prior, ["手册", "一、办理流程", "借书"], rows) == "一、办理流程"
    rows[1].metadata_json["heading_path"][0] = "另一部门"
    assert _scope(prior, ["手册", "借书"], rows) is None


@pytest.mark.parametrize("path", [
    [], ["手册"], ["旧版", "借书"], ["手册", "试点借书"], ["手册", "未编号", "借书"],
    ["手册", "一、仅限试点：", "借书"], ["手册", "一、规则", "二、例外", "借书"],
])
def test_reject_changed_root_parent_or_unmatched_outline(path):
    assert _scope(["手册", "借书"], path, []) is None


@pytest.fixture
def witness(monkeypatch):
    """Only stub database lookups. Exercise immutable membership and chapter proofs."""
    original = _row("prior", ["手册", "1. 借书"], "按证登记。\n\n**学生**\n\n上限 2 本。\n\n**教师**\n\n上限 4 本。")
    parent = ["手册", "借书"]
    rows = [_row("a", parent, "按证登记。"), _row("b", [*parent, "学生"], "上限 2 本。"),
            _row("c", [*parent, "教师"], "上限 4 本。")]
    entity = SimpleNamespace(id="book", type="document", project_id="p", stable_key="manual")
    document = SimpleNamespace(id="current", entity_id=entity.id, project_id="p",
                               metadata_json={"material_package_id": "manual-package"})
    old_doc = SimpleNamespace(id="old", metadata_json={
        **document.metadata_json, "section_revision_ids": ["old-root", original.id],
    })
    documents = [old_doc]
    historical = [_row("old-root", ["手册"], ""), original]
    roots = [_row("new-root", ["手册"], "")]
    objects = {(Revision, document.id): document, (Entity, entity.id): entity}
    session = SimpleNamespace(get=lambda model, rid: objects.get((model, rid)), scalars=lambda query: documents)

    def sections(session, doc_entity, revision):
        assert doc_entity is entity
        return historical if revision is old_doc else [*roots, *rows]

    monkeypatch.setattr(DocumentService, "_sections", staticmethod(sections))
    selected = {entity.id: document.id, **{r.entity_id: r.id for r in rows}}
    authorized = [{"revision_id": r.id, "name": r.name, "content": r.content,
                   "document_revision_id": document.id} for r in rows]

    def verify(**kwargs):
        return _witness(session, "p", original, authorized, selected, {}, **kwargs)

    return SimpleNamespace(verify=verify, rows=rows, roots=roots, historical=historical,
                           authorized=authorized, selected=selected,
                           document=document, documents=documents, entity=entity, original=original)


def test_witness_includes_all_contiguous_children_in_authorized_order(witness):
    assert witness.verify() == {
        "path": ["手册", "借书"], "added": "", "parents": ["new-root"], "members": ["a", "b", "c"],
    }


@pytest.mark.parametrize("change", [
    "other-project", "other-document", "mixed-documents", "document-selection", "chapter-selection",
    "missing-old", "ambiguous-old", "ambiguous-new", "extra-child", "interleaved", "moved-child", "reordered",
    "other-parent", "old-content", "different-projection", "different-name", "package", "prior-order",
    "missing-old-root", "missing-new-root", "duplicate-root", "preexisting-child",
])
def test_witness_rejects_stale_moved_unselected_or_unverified_inputs(witness, change):
    w = witness
    if change == "other-project":
        w.document.project_id = "elsewhere"
    elif change == "other-document":
        w.entity.stable_key = "other"
    elif change == "mixed-documents":
        w.authorized[1]["document_revision_id"] = "other"
    elif change == "document-selection":
        w.selected[w.entity.id] = "earlier"
    elif change == "chapter-selection":
        del w.selected[w.rows[-1].entity_id]
    elif change == "missing-old":
        w.historical.clear()
    elif change == "ambiguous-old":
        w.historical.append(_row("copy", ["手册", "1. 借书"], "另有内容。"))
    elif change == "ambiguous-new":
        w.rows.append(_row("copy", ["手册", "借书"], "另有内容。"))
    elif change == "extra-child":
        w.rows.append(_row("hidden", ["手册", "借书", "例外"], "仅限校内。"))
    elif change == "interleaved":
        w.rows.insert(2, _row("hidden", ["手册", "借书", "例外"], "仅限校内。"))
    elif change == "moved-child":
        w.rows[-1].metadata_json["heading_path"] = ["手册", "学生", "教师"]
    elif change == "reordered":
        w.authorized[1:] = w.authorized[:0:-1]
    elif change == "missing-old-root":
        w.historical.pop(0)
    elif change == "missing-new-root":
        w.roots.clear()
    elif change == "duplicate-root":
        w.roots.append(_row("second-root", ["手册"], ""))
    elif change == "preexisting-child":
        w.historical.append(_row("old-student", ["手册", "1. 借书", "学生"], "原已有子节。"))
    elif change == "other-parent":
        w.historical[0] = _row("old-root", ["试点手册"], "")
        w.original.metadata_json["heading_path"][0] = "试点手册"
    elif change == "old-content":
        w.original.content = w.original.content.replace("上限 2 本", "上限 3 本")
    elif change == "different-projection":
        w.authorized[-1]["content"] += "试点除外。"
    elif change == "different-name":
        w.authorized[-1]["name"] = "其他教师"
    elif change == "package":
        w.documents[0].metadata_json["material_package_id"] = "other-package"
    else:
        other = deepcopy(w.documents[0])
        other.metadata_json["section_revision_ids"] = ["different"]
        w.documents.append(other)
    assert w.verify() is None


def test_old_and_current_document_top_level_headings_need_no_invented_parent():
    assert _scope([], [], []) == ""
    assert _scope([], ["新条件"], []) is None


def test_unsplit_chapter_cannot_ignore_added_changed_removed_or_reordered_descendants(witness):
    w = witness
    w.original.content = "## 1. 借书\n\n按证登记。"
    w.authorized[:] = w.authorized[:1]
    assert w.verify() is None
    w.historical.extend([
        _row("old-b", ["手册", "1. 借书", "学生"], "上限 2 本。"),
        _row("old-c", ["手册", "1. 借书", "教师"], "上限 4 本。"),
    ])
    assert w.verify()["members"] == ["a"]
    w.rows[-1].content += "不可续借。"
    assert w.verify() is None
    w.rows[-1].content = w.historical[-1].content
    w.rows[1:] = w.rows[:0:-1]
    assert w.verify() is None
    w.rows.pop()
    assert w.verify() is None


@pytest.mark.parametrize(("text", "count"), [
    ('请看<code>示例 [1]。</code>', 1),
    ('正文。\n\n<code>\n\n示例 [1]。\n\n</code>', 1),
    ('正文。\n\n<a href="manual.md">\n\n手册。[1]。\n\n</a>', 1),
    ('详见<a href="manual.md">手册。[1]。</a>', 1),
    ('请看<span class="katex">示例 [1]。</span>', 1),
    ("正文。\n\n**参考资料**\n\n- [1] 借阅指南", 1),
    ("正文。\n\n> ## 参考资料\n> 指引。[1]", 1),
    ("借阅。[1]\n\n[1]: /guide", 1),
    ("借阅。[1]\n\n学生。[2]\n\n[2]: /guide", 2),
    ("借阅。[1]\n\n## 来源\n\n[1]: /guide", 1),
    ("借阅。[1]\n\n### 引用依据\n\n[1]: /guide", 1),
    ("借阅。[1]\n\n## 来源\n\n出处。[2]", 2),
    ("借阅。[1]\n\n### 引用依据\n\n出处。[2]", 2),
    ("请看公式 $x_{[1]}$。", 1),
    ("正文。\n\n$$\nA_{[1]}\n$$", 1),
    ("读取 rows[1]，另见 $A_{[1]}$。", 1),
    ("借阅。[1]\n\n公式 $x_{[2]}$。", 2),
])
def test_numeric_links_reference_sections_and_math_cannot_supply_body_citations(text, count):
    assert not _complete(text, count)


@pytest.mark.parametrize("text", [
    '请看<code>示例 [2]。</code>借阅。[1]\n\n先登记。[2]',
    "借阅。[1]\n\n根据公式 $x_{[2]}$ 计算。[2]",
    "借阅。[1]\n\n$$\nA_{[2]}\n$$\n\n学生。[2]",
    "借阅。[1]，见[办理][guide]。\n\n## 来源\n\n[guide]: /guide\n\n## 学生\n\n先登记。[2]",
    "借阅。[1]\n\n### 引用依据\n\n出处。[1]\n\n### 学生\n\n先登记。[2]",
])
def test_real_prose_citations_remain_valid_beside_formulas_and_links(text):
    assert _complete(text, 2)


def test_verbatim_scope_checks_parent_and_descendant_identity(witness):
    from copy import deepcopy

    w = witness
    w.authorized[:] = w.authorized[:1]
    w.historical[0] = deepcopy(w.roots[0])
    w.original.__dict__.update(deepcopy(vars(w.rows[0])))
    w.historical.extend(deepcopy(w.rows[1:]))
    assert w.verify(attest_identity=True)["verbatim"]
    assert "verbatim" not in w.verify()
    for row in w.historical:
        saved = row.entity_id
        row.entity_id += "-different"
        assert "verbatim" not in w.verify(attest_identity=True)
        row.entity_id = saved
    w.historical[-1].content += "\n"
    assert "verbatim" not in w.verify(attest_identity=True)
