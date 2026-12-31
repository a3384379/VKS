"""Pure synthetic checks for one full old chapter and its ordered replacements."""

from copy import deepcopy

import pytest
from vks_api.association_continuity import continuity


def chapter(title, body, level=3):
    return {"name": title, "content": f"{'#' * level} {title}\n\n{body}\n"}


_ANCHOR = '<a id="借阅-规则_1"></a>'
_INTRO = "仅适用于本馆会员。校外读者除外。"
_FORMULA = "| 收费项 | 公式 |\n|---|---|\n| A1 | `N_1 × 0.5` |"
_LIST = "1. 扫描编号。若读者证失效，禁止借阅。\n2. 若未超限，登记在册。"
_LINKS = "[借阅](borrow.md) · [归还](return.md)"
_BODY = f"{_INTRO}\n\n{_LIST}\n\n{_FORMULA}"
_REFLOW = _BODY.replace("。校外", "。\n\n校外").replace("。若", "。\n\n   若")


@pytest.mark.parametrize(("old", "new"), [
    ("4.1 费用", "费用（原第 4.1 节）"),
    ("1. 费用", "费用"),
    ("费用 <!-- heading-id: fee -->", "费用 <!-- heading-id: fee -->"),
])
def test_number_level_paragraphs_and_trailing_empty_anchor(old, new):
    before = chapter(old, _BODY + "\n\n" + _ANCHOR, 2)
    after = chapter(new, _REFLOW)
    after["content"] = after["content"].replace("\n", "\r\n")
    inputs = deepcopy((before, after))
    assert continuity(before, [after])
    assert inputs == (before, after)


@pytest.mark.parametrize(("old", "new"), [
    ("年度费用", "试点年度费用"), ("1. 费用", "2. 费用"), ("1.2 费用", "费用（原第 1.3 节）"),
    ("2025 年度费用", "年度费用"), ("2.5 元", "元"), ("4.5 元", "5 元"),
    ("费用 <!-- heading-id: fee -->", "费用 <!-- heading-id: pay -->"),
])
def test_preserve_title_conditions_quantities_and_explicit_identity(old, new):
    assert not continuity(chapter(old, _BODY), [chapter(new, _BODY)])


@pytest.mark.parametrize(("source", "changed"), [
    ("禁止", "允许"), ("若", "仅当"), ("校外读者除外。", ""), ("编号", "编\n\n号"),
    ("   若", "若"), ("登记", "登记并收费"), ("2. ", "1. "), ("0.5", "0.6"), ("×", "÷"),
    ("N_1", "N_2"), ("收费项", "免收费项"), ("---", ":---"),
])
def test_keep_every_scope_list_item_formula_and_table_character(source, changed):
    assert source in _REFLOW
    assert not continuity(chapter("费用", _BODY), [chapter("费用", _REFLOW.replace(source, changed))])


@pytest.mark.parametrize("body", [
    "```\n示例。假设。\n```", "金额 $a。b$。", "仅 `a。b`。",
    "| 规则 | 数量 |\n|---|---|\n| 仅限。其他。 | 2 |",
    "正文。> 反例", "正文。1. 例外", "正文。    代码", "正文。---",
])
def test_breaks_cannot_change_markdown_structure(body):
    assert not continuity(chapter("借阅", body), [chapter("借阅", body.replace("。", "。\n\n", 1))])


@pytest.mark.parametrize("tail", [
    '<a id="rule">例外</a>', '<a href="guide"></a>', "<!-- 不再适用 -->", "[例外](extra.md)",
    "```\n" + _ANCHOR, "    " + _ANCHOR, "> " + _ANCHOR,
])
def test_never_strip_real_text_links_comments_or_code(tail):
    assert not continuity(chapter("借阅", _BODY), [chapter("借阅", _BODY + "\n\n" + tail)])


def test_reject_mislabeled_empty_missing_or_composite_rows():
    row = chapter("费用", _BODY)
    for group in ([], [{}], [chapter("费用", "")], [chapter("费用", _ANCHOR)], [dict(row, name="其他")],
                  [dict(row, content=row["content"].replace("费用", "例外"))], [row, row]):
        assert not continuity(row, group)
    composite = chapter("费用", "说明。\n\n### 例外\n\n免收。")
    assert not continuity(composite, [composite])


_TABLE = "| 读者类别 | 借阅条件 |\n|---|---|\n| 学生 | 上限 2 本。仅供本馆。 |\n| 教师 | 上限 5 本。 |"
_OLD = chapter("1. 借阅", f"{_TABLE}\n\n{_LINKS}\n\n{_ANCHOR}\n\n**费用**\n\n{_BODY}", 2)
_PARTS = [
    chapter("借阅", "**读者类别　·　借阅条件**"),
    chapter("学生", "上限 2 本。\n\n仅供本馆。", 4),
    chapter("教师", "上限 5 本。\n\n" + _LINKS, 4),
    chapter("费用", _REFLOW, 4),
]


def test_lossless_table_and_standalone_label_split():
    assert continuity(_OLD, _PARTS)
    assert continuity(chapter("总则", _INTRO + "\n\n**费用**\n\n" + _BODY),
                      [chapter("总则", _INTRO), _PARTS[-1]])


@pytest.mark.parametrize(("index", "source", "changed"), [
    (0, "读者类别", "读者部门"), (0, "借阅条件", "借阅例外"), (1, "学生", "毕业生"),
    (1, "2", "5"), (1, "仅供本馆。", ""), (1, "仅供", "不限"), (2, "####", "###"),
    (2, "####", "#####"), (2, "return.md", "loan.md"), (3, "N_1", "N_2"),
    (3, "禁止", "允许"), (3, "费用", "其他"),
])
def test_split_requires_all_original_rows_links_titles_and_bodies(index, source, changed):
    parts = deepcopy(_PARTS)
    assert source in parts[index]["content"]
    for key in ("name", "content"):
        parts[index][key] = parts[index][key].replace(source, changed)
    assert not continuity(_OLD, parts)


def test_no_cross_row_borrowing_omission_reordering_or_new_scope():
    parent, a, b, c = _PARTS
    for parts in ([parent, b, a, c], [parent, a, c], [a, b, c], [parent, a, b], [parent, a, a, b, c],
                  [parent, chapter("学生", "上限 2 本。", 4),
                   chapter("教师", "仅供本馆。\n\n上限 5 本。\n\n" + _LINKS, 4), c]):
        assert not continuity(_OLD, parts)
    tail = "全部读者暂停办理。"
    old = dict(_OLD, content=_OLD["content"].replace(_LINKS, tail))
    moved = dict(b, content=b["content"].replace(_LINKS, tail))
    assert not continuity(old, [parent, a, moved, c])


@pytest.mark.parametrize("siblings", [
    (), ("2.5 上限",), ("2.3 申请", "2.5 上限"), ("3.4 申请", "2.5 上限"),
    ("2.6 申请", "2.5 上限"), ("2.4 申请", "2.5 上限", "2.5 费用"),
    ("2.5 上限", "2.6 上限"), ("2.5 上限", "例外", "2.6 申请"),
])
def test_ambiguous_decimal_prefix_without_unique_consecutive_siblings(siblings):
    assert not continuity(chapter("2.5 上限", _BODY), [chapter("上限", _BODY)], numbered_titles=siblings)


@pytest.mark.parametrize("siblings", [
    ("2.4 申请", "2.5 上限"), ("2.5 上限", "2.6 归还"),
])
def test_numbered_siblings_only_confirm_the_number(siblings):
    old = chapter("2.5 上限", _BODY)
    assert continuity(old, [chapter("上限", _BODY, 4)], numbered_titles=siblings)
    assert not continuity(old, [chapter("上限", _BODY + "新增。")], numbered_titles=siblings)
    assert not continuity(old, [chapter("额度", _BODY)], numbered_titles=siblings)


def test_keep_all_unpromoted_bold_labels_and_opaque_sentences():
    old = _BODY + "\n\n**损坏规则**\n\n原价赔偿；无需加收。\n\n" + _ANCHOR
    new = _REFLOW + '\n\n**损坏规则**\n\n原价赔偿；\n\n无需加收。\n\n' + _ANCHOR + '\n\n<a id="next"></a>'
    prior = chapter("总则", _INTRO + "\n\n**费用**\n\n" + old)
    parts = [chapter("总则", _INTRO), chapter("费用", new, 4)]
    assert continuity(prior, parts)
    assert not continuity(prior, [parts[0], chapter("费用", new.replace("损坏规则", "例外"), 4)])


@pytest.mark.parametrize("value", ["1. 规则", "> 例外", "```说明", "[资料]: /x"])
def test_table_inline_text_cannot_become_another_block_type(value):
    table = "| 类别 | 规则 |\n|---|---|\n| 常规 | " + value + " |"
    parts = [chapter("总则", "**类别　·　规则**"), chapter("常规", value, 4)]
    assert not continuity(chapter("总则", table), parts)


@pytest.fixture
def locate(monkeypatch):
    """Exercise current_context with the authorized projection, not a synthetic score."""
    from types import SimpleNamespace

    from vks_api import reading
    from vks_api.association_lineage import current_context
    from vks_api.models import Artifact, Revision

    monkeypatch.setattr(reading, "revision_policy", lambda s, r: {})
    monkeypatch.setattr(reading, "permits_project_model", lambda *args, **kwargs: True)

    def run(prior, parts, *, ids=None, hidden=(), state="draft", same_entity=False, others=(), denied=()):
        old = SimpleNamespace(**prior, id="old", project_id="p", entity_id="ref", artifact_id="old-art",
                              metadata_json={"document_key": "manual"})
        doc = SimpleNamespace(id="doc", project_id="p", metadata_json={
            "section_revision_ids": ids if ids is not None else [str(i) for i in range(len(parts))],
        })
        rows = {(Revision, "old"): old, (Revision, doc.id): doc, (Artifact, "old-art"): object()}
        selection = {"manual-entity": doc.id}
        if same_entity:
            selection["ref"] = "0"
            rows[Revision, "0"] = SimpleNamespace(**parts[0], project_id="p", entity_id="ref",
                                                  metadata_json={"document_key": "manual"})
        session = SimpleNamespace(get=lambda model, rid: rows.get((model, rid)), scalar=lambda query: "manual-entity")
        service = SimpleNamespace(_visible_revision=lambda s, actor, pid, r: r.id not in denied)
        analysis = SimpleNamespace(state=state, project_id="p") if state else None
        authorized = {
            str(i): dict(parts[i], revision_id=str(i), document_revision_id="doc", document_name="手册")
            for i in reversed(range(len(parts))) if str(i) not in hidden
        }
        for i, row in enumerate(others):
            authorized[f"external-{i}"] = dict(row, revision_id=f"external-{i}", document_revision_id="other",
                                                document_name="外部资料")
        result = current_context(service, session, None, "p", ["old"], selection, authorized, analysis=analysis)
        assert all(item["position"] == 1 for item in result)
        return [item["revision_id"] for item in result]

    return run


def test_locate_table_split_in_document_order_even_when_short_rows_have_no_fragment_hits(locate):
    parts = [*_PARTS, chapter("其他流程", "按流程归还。")]
    assert locate(_OLD, parts, others=_PARTS) == ["0", "1", "2", "3"]


@pytest.mark.parametrize("same_entity", [True, False])
def test_locate_short_standalone_label_and_reflowed_paragraph(locate, same_entity):
    old = chapter("借阅", "按证办理。\n\n**学生**\n\n限 2 本。")
    parts = [chapter("借阅", "按证办理。"), chapter("学生", "限 2 本。", 4)]
    assert locate(old, parts, same_entity=same_entity, others=[parts[1]]) == ["0", "1"]
    assert locate(chapter("借阅", _INTRO), [chapter("借阅", "仅适用于本馆会员。\n\n校外读者除外。")],
                  same_entity=same_entity) == ["0"]


def test_locate_label_split_when_only_the_long_child_matches_fragments(locate):
    old = chapter("总则", _INTRO + "\n\n**费用**\n\n" + _BODY)
    assert locate(old, [chapter("总则", _INTRO), _PARTS[-1]]) == ["0", "1"]


@pytest.mark.parametrize("change", [
    "hidden", "incomplete-manifest", "duplicate-manifest", "reordered", "moved-child", "ambiguous-parent",
    "extra-child", "inserted-grandchild", "changed-body", "changed-title", "cross-document", "frozen", "denied",
])
def test_short_split_does_not_bridge_hidden_ambiguous_or_changed_document_sections(locate, change):
    from vks_api.service import DomainError

    old = chapter("借阅", "请登记。\n\n**学生**\n\n限 2 本。\n\n**教师**\n\n限 4 本。")
    parts = [chapter("借阅", "请登记。"), chapter("学生", "限 2 本。", 4), chapter("教师", "限 4 本。", 4)]
    options = {}
    if change == "hidden":
        parts.insert(2, chapter("隐藏例外", "借阅仅限校内。", 4))
        options["hidden"] = {"2"}
    elif change == "incomplete-manifest":
        options["ids"] = ["0", "1"]
    elif change == "duplicate-manifest":
        options["ids"] = ["0", "1", "2", "2"]
    elif change == "reordered":
        options["ids"] = ["0", "2", "1"]
    elif change == "moved-child":
        parts[-1] = chapter("教师", "限 4 本。", 3)
    elif change == "ambiguous-parent":
        parts.append(chapter("借阅", "另有规定。"))
    elif change == "extra-child":
        parts.append(chapter("例外", "停办。", 4))
    elif change == "inserted-grandchild":
        parts[-1] = chapter("教师", "限 4 本。", 5)
    elif change == "changed-body":
        parts[-1] = chapter("教师", "限 5 本。", 4)
    elif change == "changed-title":
        parts[-1] = chapter("其他人员", "限 4 本。", 4)
    elif change == "cross-document":
        options["others"] = [parts.pop()]
    elif change == "frozen":
        options["state"] = "frozen"
    else:
        options["denied"] = {"doc"}
    with pytest.raises(DomainError) as error:
        locate(old, parts, **options)
    assert error.value.details == {"reason": "source_changed", "reason_code": "source_changed"}


def test_non_analysis_and_stable_identity_do_not_inherit_a_different_tree(locate):
    old = chapter("借阅", "按证办理。\n\n**学生**\n\n限 2 本。")
    parts = [chapter("借阅", "按证办理。"), chapter("学生", "限 2 本。", 4)]
    assert locate(old, parts, state=None) == []
    assert locate(old, [old, *parts], same_entity=True) == ["0"]


def test_original_independent_candidate_is_never_replaced_by_another_tree(locate, monkeypatch):
    from vks_api import association_lineage

    old = chapter("借阅", "按证办理。\n\n**学生**\n\n限 2 本。")
    parts = [chapter("借阅", "按证办理。"), chapter("学生", "限 2 本。", 4), chapter("原有依据", "单独说明。")]
    monkeypatch.setattr(association_lineage, "successors",
                        lambda name, content, rows: [row for row in rows if row["name"] == "原有依据"])
    assert locate(old, parts) == ["2"]


def test_no_search_on_unauthorized_old_body(locate, monkeypatch):
    from vks_api import association_lineage, reading
    from vks_api.service import DomainError

    monkeypatch.setattr(reading, "permits_project_model", lambda *args, **kwargs: False)
    monkeypatch.setattr(association_lineage, "_continuous_group", lambda *args: pytest.fail("restricted old source"))
    with pytest.raises(DomainError) as error:
        locate(_OLD, _PARTS)
    assert error.value.details["reason"] == "source_changed"


def test_split_capacity_counts_parent_and_never_truncates_children(locate):
    from vks_api.service import DomainError

    def sample(count):
        labels = [f"类别{i}" for i in range(count)]
        prior = chapter("借阅", "请登记。\n\n" + "\n\n".join(f"**{name}**\n\n凭证。" for name in labels))
        return prior, [chapter("借阅", "请登记。"), *(chapter(name, "凭证。", 4) for name in labels)]

    assert locate(*sample(19)) == [str(i) for i in range(20)]
    with pytest.raises(DomainError) as error:
        locate(*sample(20))
    assert error.value.details["reason"] == "source_changed"


@pytest.mark.parametrize("case", [
    "valid", "gap", "other-parent", "hidden-sibling", "missing-document", "foreign-document",
    "not-a-member", "duplicate-parent", "current-only", "changed-rule",
])
def test_numbered_split_reads_only_historical_siblings_of_the_cited_revision(case):
    """Resolve real Markdown sections through immutable document revisions in SQLite."""
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from vks_api.association_lineage import current_context
    from vks_api.documents import parse_sections
    from vks_api.models import Artifact, Entity, Project, Revision
    from vks_api.service import DomainError, sha

    old = "# 手册\n\n## 2.1 借书\n\n请登记。\n\n**学生**\n\n限 2 本。\n\n**教师**\n\n限 4 本。"
    current = "# 手册\n\n## 借书\n\n请登记。\n\n### 学生\n\n限 2 本。\n\n### 教师\n\n限 4 本。\n\n## 还书\n\n归还。"
    if case == "other-parent":
        old += "\n\n# 附录"
    if case == "duplicate-parent":
        old += "\n\n# 手册"
    if case == "current-only":
        current = current.replace("## 还书", "## 2.2 还书")
    else:
        old += "\n\n## 2.2 还书\n\n归还。"
    if case == "gap":
        old = old.replace("2.2", "2.3")
    if case == "changed-rule":
        current = current.replace("限 4 本", "限 5 本")

    engine = create_engine("sqlite://")
    try:
        for model in (Project, Artifact, Entity, Revision):
            model.__table__.create(engine)
        with Session(engine) as s:
            s.add(Project(id="p", key="p", name="手册", owner_id="owner"))
            s.add(Entity(id="guide", project_id="p", type="document", stable_key="guide"))
            s.add(Entity(id="other", project_id="p", type="document", stable_key="other"))
            authorized = {}
            selection = {"guide": "new"}
            for version, text in (("old", old), ("new", current)):
                s.add(Artifact(id=version, project_id="p", snapshot_id=version, relative_path="guide.md",
                               sha256=sha(text), size_bytes=len(text.encode()), object_key=sha(text), kind="markdown"))
                members = []
                for section in parse_sections(text, "手册"):
                    rid = f"{version}-{section['ordinal']}"
                    title, body = section["title"], section["content"]
                    members.append(rid)
                    s.add(Entity(id=rid, project_id="p", type="section", stable_key=rid))
                    s.add(Revision(id=rid, entity_id=rid, project_id="p", artifact_id=version,
                                   name=title, content=body, content_sha256=sha(body), semantic_content_sha256=sha(body),
                                   metadata_json={"heading_path": section["heading_path"], "document_key": "guide"}))
                    if version == "new":
                        selection[rid] = rid
                        authorized[rid] = {"revision_id": rid, "document_revision_id": version,
                                           "name": title, "content": body, "document_name": "手册"}
                if version == "old" and case == "missing-document":
                    continue
                if version == "old" and case == "not-a-member":
                    members.remove("old-1")
                entity = "other" if version == "old" and case == "foreign-document" else "guide"
                s.add(Revision(id=version, entity_id=entity, project_id="p", artifact_id=version, name="手册",
                               content=text, content_sha256=sha(text), semantic_content_sha256=sha(text),
                               metadata_json={"section_revision_ids": members, "section_count": len(members)}))
            s.flush()
            service = SimpleNamespace(_visible_revision=lambda s, a, p, r: case != "hidden-sibling" or r.id != "old-2")
            analysis = SimpleNamespace(project_id="p", state="draft")
            args = service, s, None, "p", ["old-1"], selection, authorized
            if case == "valid":
                result = current_context(*args, analysis=analysis)
                assert [r["revision_id"] for r in result] == ["new-1", "new-2", "new-3"]
            else:
                with pytest.raises(DomainError) as error:
                    current_context(*args, analysis=analysis)
                assert error.value.details["reason"] == "source_changed"
    finally:
        engine.dispose()
