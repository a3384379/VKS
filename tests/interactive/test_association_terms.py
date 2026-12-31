"""Synthetic, in-memory checks for stable chapter identity and field declarations."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from vks_api.association_grounding import source_index
from vks_api.association_lineage import stable_body
from vks_api.association_terms import terminology
from vks_api.models import Artifact, Entity, Project, Revision
from vks_api.service import sha

_TITLE = "办理事项 <!-- heading-id: borrow -->"
_BODY = "提交借阅请求。\n\n拒绝 cardId 重复、bookList 为空或 shelfIds 缺失。"
_CONTEXT = [{"position": 1, "revision_id": "new", "changed": True}]


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    try:
        for model in (Project, Artifact, Entity, Revision):
            model.__table__.create(engine)
        with Session(engine) as s:
            for pid in ("p", "other"):
                s.add(Project(id=pid, key=pid, name=pid, owner_id="owner"))
            yield s
    finally:
        engine.dispose()


def _chapter(s, rid, text, *, name="词表", entity=None, document="guide", package="a", pid="p"):
    eid = entity or rid
    if not s.get(Entity, eid):
        s.add(Entity(id=eid, project_id=pid, type="section", stable_key=eid))
    digest = sha(text)
    s.add(Artifact(id=rid, project_id=pid, snapshot_id=rid, relative_path="synthetic/guide.md",
                   sha256=digest, size_bytes=len(text.encode()), object_key=digest, kind="markdown"))
    row = Revision(id=rid, project_id=pid, entity_id=eid, artifact_id=rid, name=name, content=text,
                   content_sha256=digest, semantic_content_sha256=digest,
                   metadata_json={"document_key": document, "material_package_id": package})
    s.add(row)
    s.flush()
    return row


def _pair(s, *, title=_TITLE, moved=True, body=_BODY, new_title=None, actual_heading=None):
    _chapter(s, "old", f"## {actual_heading or title}\n{body}\n\n<a id=\"end-1\"></a>", name=title)
    name = new_title or title
    header = f"## {actual_heading}" if actual_heading else f"### {name}"
    _chapter(s, "new", f"{header}\n{body}", name=name, entity="new" if moved else "old")
    return SimpleNamespace(project_id="p", metadata_json={"citation_revision_ids": ["old"]}, content=body)


def _proof(s, point, hidden=None, context=None):
    service = SimpleNamespace(_visible_revision=lambda session, actor, pid, row: row.id != hidden)
    return stable_body(service, s, "actor", "p", point, _CONTEXT if context is None else context)


def _authorized(s, *ids):
    rows = (s.get(Revision, rid) for rid in ids)
    return {row.id: {"revision_id": row.id, "name": row.name, "content": row.content} for row in rows}


@pytest.mark.parametrize(("title", "moved"), [("办理事项", False), (_TITLE, True)])
def test_same_entity_or_unique_explicit_heading_allows_only_level_and_trailing_anchor(session, title, moved):
    assert _proof(session, _pair(session, title=title, moved=moved)) == "new"


@pytest.mark.parametrize("change", [
    {"title": "办理事项"},
    {"title": "办理事项 `<!-- heading-id: borrow -->`"},
    {"title": _TITLE + " <!-- heading-id: books -->"},
    {"title": _TITLE + " 附注"},
    {"new_title": "办理事项 <!-- heading-id: books -->"},
    {"new_title": "手续说明 <!-- heading-id: borrow -->"},
    {"actual_heading": "另一节"},
    {"body": ""},
])
def test_same_display_name_or_marker_alone_cannot_certify_a_different_entity(session, change):
    assert _proof(session, _pair(session, **change)) is None


@pytest.mark.parametrize("edit", [
    "仅适用于试点。\n\n" + _BODY, _BODY.replace("拒绝", "允许"), _BODY + "\n\n例外：试用卡。",
    _BODY + "\n\n<!-- 旧版 -->", _BODY + '\n\n<a id="end-1">限制</a>', _BODY + "\n\n[补充](a.md)",
    _BODY + "\n\n```\n其他说明\n```",
])
def test_changed_prose_markup_or_navigation_is_not_an_identical_body(session, edit):
    point = _pair(session)
    session.get(Revision, "new").content = "### " + _TITLE + "\n" + edit
    assert _proof(session, point) is None


@pytest.mark.parametrize("rid", ["old", "new"])
@pytest.mark.parametrize("change", [
    "hidden", "source", "trace", "confidential", "allow_external", "allow_platform_llm",
    "other_project", "other_document", "missing_document",
])
def test_both_revisions_must_be_visible_authorized_and_in_the_same_document(session, rid, change):
    point = _pair(session)
    row = session.get(Revision, rid)
    art = session.get(Artifact, rid)
    if change in {"source", "trace"}:
        art.kind = change
    elif change == "confidential":
        art.sensitivity = change
    elif change.startswith("allow_"):
        art.metadata_json = {change: False}
    elif change == "other_project":
        row.project_id = "other"
    elif change.endswith("document"):
        row.metadata_json = {"document_key": "other" if change == "other_document" else ""}
    assert _proof(session, point, hidden=rid if change == "hidden" else None) is None


def test_proof_requires_one_direct_citation_and_its_unique_successor(session):
    point = _pair(session)
    assert _proof(session, point, context=[]) is None
    assert _proof(session, point, context=[dict(_CONTEXT[0], position=2)]) is None
    assert _proof(session, point, context=[*_CONTEXT, dict(_CONTEXT[0], revision_id="other")]) is None
    point.metadata_json["citation_revision_ids"].append("other")
    assert _proof(session, point) is None


def test_only_current_authorized_declarations_in_the_same_project_and_package_are_used(session):
    point = _pair(session)
    stable = _proof(session, point)
    _chapter(session, "glossary", "借书证 `cardId`、书目 bookId、书架 shelfId、条码 scanCode。")
    _chapter(session, "unselected", "信用卡 cardId。")
    _chapter(session, "wrong-package", "银行卡 cardId。", package="other")
    _chapter(session, "wrong-project", "会员卡 cardId。", pid="other")
    visible = _authorized(session, "new", "glossary", "wrong-package", "wrong-project")
    terms = terminology(session, "p", point, stable, visible)
    # A list may use the noun from a single ID. Explicit plural IDs need
    # their own declaration and an unrelated field is never inferred.
    assert terms == (("bookList", "书目"), ("cardId", "借书证"))
    slots = source_index(visible.values(), stable_source=stable, terms=terms)
    assert slots["new"].stable and slots["new"].terms == terms
    assert all(not slot.stable and not slot.terms for rid, slot in slots.items() if rid != stable)
    assert not terminology(session, "p", point, stable, _authorized(session, "new", "wrong-package"))
    assert not terminology(session, "p", point, stable, _authorized(session, "glossary"))
    assert not terminology(session, "p", point, None, visible)


def test_conflicting_authorized_labels_remove_only_the_ambiguous_term(session):
    point = _pair(session)
    stable = _proof(session, point)
    _chapter(session, "one", "借书证 cardId、书架 shelfIds。")
    _chapter(session, "repeat", "借书证 cardId。")
    _chapter(session, "two", "银行卡 cardId。")
    visible = _authorized(session, "new", "one", "repeat")
    assert terminology(session, "p", point, stable, visible) == (("cardId", "借书证"), ("shelfIds", "书架"))
    visible.update(_authorized(session, "two"))
    assert terminology(session, "p", point, stable, visible) == (("shelfIds", "书架"),)


@pytest.mark.parametrize("text", [
    "错误示例：借书证 cardId。", "旧版：借书证 cardId。", "不使用：借书证 cardId。",
    "## 参考资料\n\n借书证 cardId。", "借书证 cardIds。", "借书证 cardIdentifier。",
    "撤销：借书证 cardId。", "借书证 cardId 已撤销。", "借书证 cardList。", "书目 bookIds。",
    "```text\n借书证 cardId。\n```", "    借书证 cardId。", "> 借书证 cardId。",
    "## 错误示例\n\n### 字段名\n\n借书证 cardId。", "<span>借书证 cardId。</span>",
])
def test_examples_withdrawn_and_near_match_labels_are_not_declarations(session, text):
    point = _pair(session)
    _chapter(session, "glossary", text)
    assert not terminology(session, "p", point, _proof(session, point), _authorized(session, "new", "glossary"))


def test_absent_package_cannot_link_two_unclassified_materials(session):
    point = _pair(session)
    stable = _proof(session, point)
    session.get(Revision, stable).metadata_json = {"document_key": "guide"}
    _chapter(session, "glossary", "书架 shelfIds。", package=None)
    assert not terminology(session, "p", point, stable, _authorized(session, "new", "glossary"))


@pytest.mark.parametrize("intent", ["提交借阅请求。", "拒绝重复卡号。"])
def test_no_lookup_without_a_request_and_its_denial_condition(session, intent):
    point = _pair(session)
    point.content = intent
    _chapter(session, "glossary", "书架 shelfIds。")
    assert not terminology(session, "p", point, _proof(session, point), _authorized(session, "new", "glossary"))


def test_singular_and_plural_declarations_do_not_share_one_key(session):
    point = _pair(session, body="提交借阅请求。\n\n拒绝 cardId 缺失或 cardIds 为空。")
    stable = _proof(session, point)
    _chapter(session, "single", "借书证 cardId。")
    _chapter(session, "many", "借书证 cardIds。")
    _chapter(session, "ambiguous", "会员卡 cardIds。")
    visible = _authorized(session, "new", "single")
    assert terminology(session, "p", point, stable, visible) == (("cardId", "借书证"),)
    visible.update(_authorized(session, "many"))
    assert terminology(session, "p", point, stable, visible) == (("cardId", "借书证"), ("cardIds", "借书证"))
    visible.update(_authorized(session, "ambiguous"))
    assert not terminology(session, "p", point, stable, visible)


def test_hint_derives_only_a_unique_bound_paragraph_with_access_to_the_draft(session):
    from vks_api.association_drafts import reading_hint
    from vks_api.association_grounding import bound_passage

    source = _chapter(session, "guide", "开馆说明。\n\n归还时核验卡号。", name="开放说明")
    content = "## 开放说明\n\n归还时核验卡号。 [1]"
    point = _chapter(session, "note", content)
    point.metadata_json = {"citation_revision_ids": ["guide"]}
    art = session.get(Artifact, "note")
    row = _authorized(session, "guide")["guide"]
    current = {"origin": "model", "validity_status": "valid", "excluded": False, "point_revision_id": point.id,
               "sections": [row], "summary": content}
    service = SimpleNamespace(_visible_revision=lambda *_: True)
    generation = {"lineage_digest": "proof", "input_revision_ids": ["guide"]}

    def hint():
        return reading_hint(service, session, "actor", "p", {"allow_source": False}, current, row)

    assert hint() is None
    art.metadata_json = {"interactive_generation": generation}
    assert hint()[1]["bound_passage"] == 2
    assert content not in str(hint()[1])
    art.metadata_json = {"interactive_generation": generation, "allow_external": False}
    assert hint() is None
    art.metadata_json = {"interactive_generation": {**generation, "input_revision_ids": ["guide", "other"]}}
    assert hint() is None
    assert bound_passage({**row, "content": source.content + "\n\n归还时核验卡号。"}, content) is None
    assert bound_passage(row, content.replace("归还", "借阅")) is None


def test_only_unambiguous_explicit_lecture_refusals_can_skip_a_repeat():
    from vks_api.association_decisions import explicit_gap, lecture_identity

    response = {"section_revision_ids": [], "confidence": 0.1, "explanation": "依据不足", "unknowns": ["缺入口依据"]}
    assert explicit_gap(response)
    for change in [{"unknowns": []}, {"unknowns": [" "]}, {"confidence": 0.75},
                   {"section_revision_ids": ["s"]}, {"explanation": "请求超时"}]:
        assert not explicit_gap({**response, **change})
    actor = SimpleNamespace(id="viewer", project_id="p", human=True, credential_id="c", scopes=["read"])
    key = lecture_identity(actor, "p", "snapshot", {"passage": 1})
    assert key != lecture_identity(actor, "p", "snapshot", {"passage": 2})
    assert key != lecture_identity(actor, "p", "next", {"passage": 1})
    actor.scopes.append("write")
    assert key != lecture_identity(actor, "p", "snapshot", {"passage": 1})
