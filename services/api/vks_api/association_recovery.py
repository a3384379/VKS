"""Repair citation destinations only. Never grant authority to rewrite an old claim."""

import re
import unicodedata
from html import unescape
from html.parser import HTMLParser
from itertools import pairwise

from sqlalchemy import select

from .association_continuity import _MARKDOWN, boundary_note, continuity, same_title
from .association_lineage import evidence_body
from .association_protection import _citations
from .association_roles import blocked
from .association_text import has_unmapped_citations, prose_numbers
from .models import Artifact, Entity, Revision
from .service import canonical, sha


def ordered_sources(groups):
    # Old numeric references retain their positions even on older readers.
    return [g[0] for g in groups] + [rid for g in groups for rid in g[1:]]


def citation_groups(point, ordered_ids):
    """Only expose a complete, ordered partition of the visible body citations."""
    data = point.metadata_json
    groups = data.get("citation_groups")
    if not isinstance(groups, list) or not groups or not all(
        isinstance(g, list) and g and all(isinstance(r, str) and r for r in g) for g in groups
    ):
        return None
    ids = ordered_sources(groups)
    if (len(ids) != len(set(ids)) or ids != data.get("citation_revision_ids")
            or ids != list(ordered_ids)[:len(ids)]):
        return None
    return groups


def public_mapping(point, citations):
    groups = citation_groups(point, (row["revision_id"] for row in citations))
    if not groups:
        return {}
    return {"citation_groups": groups, "recovery": bool(point.metadata_json.get("citation_recovery"))}


class _OpaqueTags(HTMLParser):
    """Track raw HTML surrounding Markdown, including across paragraph breaks."""

    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        if (tag in {"a", "code", "pre", "script", "math"} or tag in self.tags
                or any(k == "class" and "katex" in (v or "").lower() for k, v in attrs)):
            self.tags.append(tag)

    def handle_endtag(self, tag):
        if self.tags and self.tags[-1] == tag:
            self.tags.pop()


def _rendered_numbers(source):
    # Match the reader's link, code and math exclusions. MarkdownIt exposes
    # text inside raw tags as ordinary text, even for a multiline container.
    html = _OpaqueTags()
    for block in _MARKDOWN.parse(source):
        if block.type == "html_block":
            html.feed(block.content)
        linked = False
        for token in block.children or ():
            if token.type == "html_inline":
                html.feed(token.content)
            elif token.type in ("link_open", "link_close"):
                linked = token.type == "link_open"
            elif token.type == "text" and not linked and not html.tags:
                yield from re.findall(r"\[([0-9]+)\]", token.content)


def _complete(text, count):
    if not count or has_unmapped_citations(text, count):
        return False
    body = evidence_body(text)
    marked, markers, refs = _citations(body)
    expected = {str(i + 1) for i in range(count)}

    # Replacing occurrences by serial numbers can break Markdown reference
    # links. Require the same original numbers, in order, before trusting any
    # tagged position. Removing headings must not create new citations either.
    for numbers in (prose_numbers, _rendered_numbers):
        original = list(numbers(body))
        positions = list(numbers(marked))
        if (any(len(i) > 5 or int(i) >= len(markers) for i in positions)
                or [markers[int(i)][1] for i in positions] != original):
            return False
        if body != text:
            full = numbers(text)
            if any(number not in full for number in original):
                return False
        if {refs[i] for i in positions if i in refs} != expected:
            return False
    return True


def check_copy(original, point, generation, sections, groups):
    if (len(sections) != len(set(sections)) or not original or point.title != original.name or point.summary != original.content
            or groups != generation["citation_groups"] or sections != ordered_sources(groups)
            or not _complete(original.content, len(groups))):
        blocked("citation_mismatch")


def _siblings(rows, path):
    return tuple(r.name for r in rows if r.metadata_json["heading_path"][:-1] == path[:-1])


def _scope(before, after, old_rows):
    """Match each inherited scope. A new outline container needs a separate semantic review."""
    if not before and not after:
        return ""
    if not before or not after:
        return None
    extra = len(after) - len(before)
    if extra not in (0, 1):
        return None
    if extra and (not before or not re.fullmatch(r"(?:[一二三四五六七八九十]+、|[0-9]+\. )[^。；：\n]+", after[1])):
        return None
    for i, name in enumerate(before):
        if not same_title(name, after[i + (extra if i else 0)], numbered_titles=_siblings(old_rows, before[:i + 1])):
            return None
    if extra and _RESTRICTED.search(after[1]):
        return None
    return after[1] if extra else ""


_RESTRICTED = re.compile(
    r"作废|已废|失效|废止|历史版本专用|过期|错误示例|反例|反面|停用本|仅供|仅限|只限|仅适用|禁止|不得|无效|不适用"
    r"|适用(?:对象|于|范围)|只对|只允许|只可|方可|必须|生效|例外|除外|作准|更正|废除|适用条件|上限|下限|一律|撤销本|以.+为准"
    r"|\b(?:invalid|deprecated|obsolete|forbidden|restricted|only)\b", re.IGNORECASE,
)


def _scope_blocks(text):
    body = text.partition("\n")[2].strip()
    body = re.sub(r'(?m)^<a id="[\w-]+"></a>$', "", body)
    body = re.sub(r"(?<=[。；])\n\n(?=[^\s|#>*<\[])", "", body)
    return [block for block in re.split(r"\n{2,}", body) if block]


_OVERRIDE = re.compile(
    r"原(?:有|来|文|规则|规定|文档|流程)|以上|下列|如下|改为|变更为|不再|替换|修正|覆盖|废弃|撤销|例外|"
    r"以下|全部|仅当|不允许|不应|只可|只能|仅可|不得|推翻|取消|限制|新增条件|改用|不正确|"
    r"\b(?:instead|replace|supersede|invalid|except|no longer|override|must|shall)\b",
    re.IGNORECASE,
)


def _neutral_note(text):
    from .association_protection import _RULE, _SCOPE

    # Reject hidden markup and escaped restrictions before any model call.
    visible = unicodedata.normalize("NFKC", unescape(text)).replace("**", "")
    if (visible != unicodedata.normalize("NFKC", text).replace("**", "")
            or re.search(r"[<>&\\\[\]*_`~]|[\u200b-\u200f\ufeff]", visible)):
        return False
    plain = re.sub(r"\s+", "", visible)
    # A reading cue cannot license another assertion after a comma or stop.
    if (re.search(r"[。！？.!?;,，；]", plain[:-1])
            or not re.search(r"先(?:找|看|读|查|核|选|定位)", plain)):
        return False
    if re.search(r"\d|限|暂停|停止|面向|对象为|只对|改按|不可|不再|无须|都应|均应|都要|均要|务必|只向|仅|[零一二两三四五六七八九十百千万]+(?:次|人|项|元|天|日|本|件)", plain):
        return False
    return not any(pattern.search(value) for value in (visible, plain)
                   for pattern in (_OVERRIDE, _RESTRICTED, _RULE, _SCOPE))


_READING_LINK = re.compile(r"((?:另见|详见|参见|参考)\[([^\[\]\n]+)\]\(([\w./-]+\.md))#([\w.-]+)\)")


def _reading_anchor(old, current):
    # Only a more precise secondary reading link can keep the same identity.
    # A fragment on an operative condition or a changed path is not equivalent.
    if any(symbol in current for symbol in ("\\", "`", "<", ">")):
        return None
    link = _READING_LINK.search(current)
    if (not link or link[3].startswith("/") or current.count("](") != 1
            or current[link.end():] not in ("", "。")
            or old != current[:link.end(1)] + current[link.end() - 1:]):
        return None
    # Keep earlier clauses when checking operative language. Only the
    # immediate subject is allowed to prefix an optional reading link.
    sentence = re.split("[。！？]", current[:link.start()])[-1].strip()
    prefix = re.split("[；，]", sentence)[-1].strip()
    if prefix and (not link[0].startswith("另见") or not re.fullmatch(r"[\u4e00-\u9fff]{1,48}", prefix)):
        return None
    if (_RESTRICTED.search(sentence + link[2] + link[4])
            or re.search(r"条件|依据|标准|限制|按此|执行|适用", sentence)):
        return None
    return link[0]


def _reading_guide(block, current):
    # A plain reading hint can accompany a linked Q&A. Keep hard bans,
    # avoid markup that changes adjacent blocks, and include it in the veto.
    return (_neutral_note(block)
            and any(re.fullmatch(r"> \*\*[^*\n]+[？?]\*\*\n>(?:[^\n]*\n>)*[^\n]*", b)
                    and "](#" in b for b in current)
            and re.fullmatch(r"[^\n<>\[\]*|#`]{1,200}。", block))


def scope_continues(before, after, *, additions=None):
    """Inherited text must persist in order. Only navigation can be added."""
    old = _scope_blocks(before)
    current = _scope_blocks(after)
    for block in current:
        if old and block == old[0]:
            old.pop(0)
            continue
        if old and (link := _reading_anchor(old[0], block)):
            # Only the fragment on this exact secondary link is new.
            if additions is not None:
                additions.append({"anchor": link})
            old.pop(0)
            continue
        # A navigation label can name an operation such as cancelling a record.
        # Only linked table labels are navigation; keep prohibitions in surrounding prose.
        scan = re.sub(r"\[[^\]\n]+\]\(#[^()\s]+\)", "", block) if block.startswith("|") else block
        if _RESTRICTED.search(scan):
            return False
        if "](" not in block and not any("](" in sibling for sibling in current):
            return False
        if ("](" not in block and not re.fullmatch(r"\*\*[^*\n]+\*\*", block)
                and not re.fullmatch(r"[^。\n]+？[^？\n]+。", block) and not _reading_guide(block, current)):
            return False
        if additions is not None:
            additions.append(block)
    return not old


_FAILURE = re.compile(r"失败|报错|出错|错误|异常|找不到|查不到|未找到|无法找到")
_LITERAL = re.compile(r"[+-]?\d+(?:\.\d+)?|[A-Za-z]+[A-Za-z_0-9]*")


def _failure_note(old, current, note):
    """Nominate only a trailing diagnostic for a separately attested existing failure.

    The retained premise and outcome must be real prose in this same chapter.
    A candidate is not a finding of equivalence, even when its literals match.
    """
    from .association_scope import source_blocks

    if (len(note) > 400 or current["content"].count(note) != 1
            or current["content"].replace("\n\n" + note, "", 1) != old["content"]):
        return None
    header, sep, text = note[2:].partition("**")
    if (not sep or not _FAILURE.search(header) or not header.endswith(("时", "排查", "处理"))
            or not re.fullmatch(r"[\w ，,。:：、−-]+", header + text)
            or _OVERRIDE.search(note) or _RESTRICTED.search(note)):
        return None
    first, *steps = text.lstrip("，,：: ").removesuffix("。").split("。")
    if re.search(r"允许|可以|成功|改成|重新|改用|不必|无需|忽略|跳过|绕过|优先|至少|最多|不能|不再|不会|即使|无论", first):
        return None
    # No remedial action or alternate success branch. A warning about
    # substituting a different object still needs the semantic veto below.
    for step in steps:
        if not re.fullmatch(r"(?:记录|检查|排查|保留|核对|查看|确认).+|不能用[^，,。]+(?:代替|替代)", step):
            return None
        if re.search(r"如果|否则|或可|可以|允许|需要|应当|须|执行|重试|通过|成功|自动|修改|删除|跳过|绕过|撤销|作废", step):
            return None
    blocks = source_blocks(old)[0]
    failures = [part.strip() for b in blocks if not b.startswith(("|", ">"))
                for part in re.split("[。！？；\n]", b)
                if re.search(r"(?:会|则|导致|造成|引发|返回|提示).*(?:失败|报错|错误|异常)", part)]
    if len(failures) != 1:
        return None
    failure = failures[0]
    if (not 8 <= len(failure) <= 160 or old["content"].count(failure) != 1
            or failure in note or re.search(r"不会|不再|并非|不代表|反例|示例|假设", failure)):
        return None
    # Match the old complete condition, never just a shared subject or a
    # number somewhere else in the chapter. Retain the exact original quotes.
    def compact(value):
        return re.sub(r"[ \t`]", "", value).replace("−", "-").replace("带有", "带")

    premise = re.match(r"(?:如果|若)([^，。]+)，", first)
    if (not premise or _LITERAL.search(header + first[premise.end():] + "".join(steps))
            or not re.fullmatch(r"[^，。]{0,60}(?:仍无|仍未|仍找不到|仍查不到|依然无|依然未)[^，。]{0,30}，"
                                r"[^，。]{0,24}(?:抛出|返回|提示|出现|显示|导致|引发|报出)[^，。]{0,40}(?:错误|失败|异常|报错)",
                                first[premise.end():])):
        return None
    matches = []
    for block in blocks:
        sentences = re.split("[。！？；\n]", block)
        for previous, sentence in pairwise(sentences):
            rule = previous.strip()
            clause = sentence.strip().partition("，")[0]
            if (not clause.endswith("时") or not 6 <= len(clause) <= 100
                    or not 6 <= len(rule) <= 160 or not re.search(r"按|依据|由|以", rule)
                    or re.search(r"示例|反例|假设|例如|如果|假如|否则|除外|仅限", rule)
                    or any(old["content"].count(q) != 1 or q in note for q in (rule, clause))):
                continue
            value, original = compact(premise[1]), compact(clause[:-1])
            if not value.endswith(original):
                continue
            qualifier = value[:-len(original)]
            # Restore an explicit possessive only from the adjacent rule.
            # Never accept a free prefix, especially a negation or branch.
            if qualifier and not (re.fullmatch(r"原[\u4e00-\u9fff]{1,12}的", qualifier)
                                  and qualifier[:-1] in compact(rule)):
                continue
            if (rule + "。" in old["content"] and failure + "。" in old["content"]
                    and old["content"].index(clause) < old["content"].index(failure)):
                matches.append({"rule": rule + "。", "condition": clause, "failure": failure + "。"})
    return matches[0] if len(matches) == 1 else None


def _document(s, pid, doc, chapter, selection, cache):
    """Use immutable document membership, including for old chapters without a package field."""
    from .documents import DocumentService

    key = (doc.id, chapter.artifact_id)
    if key in cache:
        return cache[key]
    entity = s.get(Entity, doc.entity_id)
    if (not entity or entity.project_id != pid or entity.type != "document"
            or selection.get(entity.id) != doc.id or entity.stable_key != chapter.metadata_json.get("document_key")):
        return None
    current = doc.metadata_json
    prior = list(s.scalars(select(Revision).where(
        Revision.project_id == pid, Revision.entity_id == doc.entity_id, Revision.artifact_id == chapter.artifact_id,
    )))
    # Multiple saves can share an artifact. Refuse conflicting ownership or order.
    fields = ("material_package_id", "material_path", "logical_source_key")
    if not prior or any(r.metadata_json.get(f) != current.get(f) for r in prior for f in fields):
        return None
    meta = prior[0].metadata_json
    if not meta.get("section_revision_ids") or any(
        r.metadata_json.get("section_revision_ids") != meta["section_revision_ids"] for r in prior
    ):
        return None
    old = DocumentService._sections(s, entity, prior[0])
    new = DocumentService._sections(s, entity, doc)
    for row in (*old, *new):
        m = row.metadata_json
        if (m.get("material_package_id", current.get("material_package_id")) != current.get("material_package_id")
                or not isinstance(m.get("heading_path"), list) or m["heading_path"][-1:] != [row.name]):
            return None
    cache[key] = old, new
    return old, new


def _witness(s, pid, before, chapters, selection, cache, *, attest_identity=False):
    doc = s.get(Revision, chapters[0]["document_revision_id"])
    if not doc or doc.project_id != pid or any(c["document_revision_id"] != doc.id for c in chapters):
        return None
    pair = _document(s, pid, doc, before, selection, cache)
    if not pair:
        return None
    old, new = pair
    ids = [c["revision_id"] for c in chapters]
    if before.id not in {r.id for r in old}:
        return None
    start = next((i for i, r in enumerate(new) if r.id == ids[0]), None)
    if start is None:
        return None
    members = new[start:start + len(ids)]
    if [r.id for r in members] != ids:
        return None
    path = members[0].metadata_json["heading_path"]
    if (any(r.metadata_json["heading_path"][:-1] != path for r in members[1:])
            or any(r.content != c["content"] or r.name != c["name"] or selection.get(r.entity_id) != r.id
                   for r, c in zip(members, chapters, strict=True))):
        return None
    previous = before.metadata_json["heading_path"]
    if (sum(r.metadata_json["heading_path"] == path for r in new) != 1
            or sum(r.metadata_json["heading_path"] == previous for r in old) != 1):
        return None
    added = _scope(previous[:-1], path[:-1], old)
    if added is None:
        return None
    original = {"name": before.name, "content": before.content}
    siblings = _siblings(old, previous)
    note = failure = None
    if not continuity(original, chapters, numbered_titles=siblings):
        if len(chapters) != 1:
            return None
        note = boundary_note(original, chapters[0], numbered_titles=siblings)
        if not note:
            return None
        if not _neutral_note(note):
            if before.entity_id != members[0].entity_id or previous != path:
                return None
            failure = _failure_note(original, chapters[0], note)
            if not failure:
                return None
    def descendants(rows, prefix):
        return [r for r in rows if r.metadata_json["heading_path"][:len(prefix)] == prefix][1:]

    existing = descendants(old, previous)
    children = descendants(new, path)
    if len(ids) == 1:
        if len(existing) != len(children) or any(
            a.metadata_json["heading_path"][len(previous):] != b.metadata_json["heading_path"][len(path):]
            or not continuity({"name": a.name, "content": a.content}, [{"name": b.name, "content": b.content}])
            for a, b in zip(existing, children, strict=True)
        ):
            return None
    elif existing or children != members[1:]:
        return None
    parents = []
    for i in range(1, len(path)):
        matches = [r for r in new if r.metadata_json["heading_path"] == path[:i]]
        if len(matches) != 1:
            return None
        parents.append(matches[0].id)
    if any(sum(r.metadata_json["heading_path"] == previous[:i] for r in old) != 1
           for i in range(1, len(previous))):
        return None
    previous_parents = [r for r in old if r.metadata_json["heading_path"] in
                        [previous[:i] for i in range(1, len(previous))]]
    current_parents = [r for r in new if r.id in parents]
    if added:
        previous_parents.insert(1, None)
    changes = {members[0].id: [note]} if note else {}
    for a, b in zip(previous_parents, current_parents, strict=True):
        blocks = []
        if not scope_continues(a.content if a else "", b.content, additions=blocks):
            return None
        if blocks:
            changes[b.id] = blocks
    # Only attest to exact identity across the reviewed scope. A matching
    # leaf is insufficient when a parent or subordinate section was edited.
    identical = attest_identity and len(ids) == 1 and not changes and not added and all(
        a.entity_id == b.entity_id and a.name == b.name and a.content == b.content
        and a.metadata_json["heading_path"] == b.metadata_json["heading_path"]
        for a, b in zip([*previous_parents, before, *existing], [*current_parents, *members, *children], strict=True)
    )
    return {"path": path, "added": added, "parents": parents, "members": ids,
            **({"changes": changes} if changes else {}), **({"failure": failure} if failure else {}),
            **({"verbatim": True} if identical else {})}


def _origin_citations(engine, s, actor, pid, point, art, old, direct):
    """Reconcile exact intermediate reattachments with original generation provenance."""
    origins = point.metadata_json.get("citation_ancestor_ids", list(direct))
    if (not isinstance(origins, list) or len(origins) != len(direct) or not all(isinstance(r, str) for r in origins)
            or len(set(origins)) != len(origins) or not set(origins).issubset(old.get("input_revision_ids", ()))
            or not set(origins).issubset(r["revision_id"] for r in art.metadata_json.get("input_revision_provenance", []))):
        return False
    for rid, oid in zip(direct, origins, strict=True):
        if rid == oid:
            continue
        a, b = s.get(Revision, oid), s.get(Revision, rid)
        if (not engine.service._visible_revision(s, actor, pid, a) or not b or a.entity_id != b.entity_id
                or a.name != b.name or a.content != b.content or a.semantic_content_sha256 != b.semantic_content_sha256
                or any(a.metadata_json.get(k) != b.metadata_json.get(k)
                       for k in ("material_package_id", "document_key", "heading_path"))):
            return False
    return True


def recover(engine, s, actor, pid, form, current, plan, selection, authorized, key, version, stamp):
    from .association_rebind import LocalRenewal, context_digest, plan_digest

    supplemental = (form._maintenance and form._verified_entry in plan.roles.supplements
                    and form.additional_section_revision_ids == [form._verified_entry])
    if (current["validity_status"] != "stale" or current["origin"] != "model" or current["excluded"]
            or not form.binding_id or form.base_preview_id or form._previous_evidence
            or ((form.instruction.strip() or form.additional_section_revision_ids) and not supplemental)
            or len(plan.required) > 20
            or form.target.model_dump(exclude={"open_steps"}) != {
                k: v for k, v in current["target"].items() if k != "open_steps"
            }):
        return None
    point = s.get(Revision, current["point_revision_id"])
    art = s.get(Artifact, point.artifact_id)
    old = art.metadata_json.get("interactive_generation", {})
    direct = plan.roles.direct
    # The point can inherit a much older prototype in original_artifact_id.
    # Its last immutable preview binds the actual article to the exact target.
    if old.get("preview_id"):
        from .service import DomainError

        try:
            previous = engine._read_reassociation_preview(s, actor, pid, old["preview_id"])
        except DomainError:
            return None
        origin, result = previous["form"], previous["result"]
        if (origin.get("package_id") != form.package_id or origin.get("target") != current["target"]
                or result.get("title") != point.name or result.get("explanation") != point.content):
            return None
    elif art.metadata_json.get("original_artifact_id") != form.package_id:
        return None
    if (point.name != current["title"] or point.content != current["summary"]
            or not old.get("model_id") or old.get("origin") != "model" or old.get("confidence", 0) < .7
            or not _origin_citations(engine, s, actor, pid, point, art, old, direct)
            or len(plan.context) != len(plan.required) or tuple(direct) == plan.required):
        return None
    prior = citation_groups(point, direct)
    if not prior:
        if "citation_groups" in point.metadata_json:
            return None
        prior = [[rid] for rid in direct]
    if not _complete(point.content, len(prior)):
        return None
    witnesses, moves, cache = [], {}, {}
    for i, rid in enumerate(direct, 1):
        group = [c["revision_id"] for c in plan.context if c["position"] == i]
        if not group or any(item not in authorized for item in group):
            return None
        source = s.get(Revision, rid)
        proof = _witness(s, pid, source, [authorized[item] for item in group], selection, cache,
                         attest_identity=bool(plan.diagrams))
        if proof is None:
            return None
        witnesses.append(proof)
        moves[rid] = group
    # Authorize contextual material independently. Do not forward old drafts,
    # old chapters or document-wide text to the model.
    context = list(dict.fromkeys(r for row in witnesses for r in row["parents"]))
    if set(context) - authorized.keys():
        return None
    # Sections of one document have the same artifact and access policy.
    # _mapped_sections has checked every entity and artifact membership.
    for previous, _ in cache.values():
        if not engine.service._visible_revision(s, actor, pid, previous[0]):
            return None
    groups = [[item for rid in old_group for item in moves[rid]] for old_group in prior]
    order = ordered_sources(groups)
    if len(order) != len(set(order)) or set(order) != set(plan.required):
        return None
    positions = {item: i for i, group in enumerate(groups, 1) for item in group}
    generation = {
        "origin": "model", "model_id": old["model_id"], "confidence": old["confidence"],
        "verified_entry": form._verified_entry if supplemental else None,
        "unknowns": old.get("unknowns", []), "request_key": key, "local_rebind": True,
        "lineage_digest": plan_digest(plan), "input_revision_ids": list(dict.fromkeys(order + context)), "context_digest": context_digest(form),
        "citation_groups": groups, "citation_recovery": sha(canonical([point.id, point.content_sha256,
            form.binding_id, form.binding_version, groups, witnesses, plan_digest(plan)])),
    }
    result = {
        "title": point.name, "explanation": point.content, "confidence": old["confidence"],
        "model_id": old["model_id"], "unknowns": list(old.get("unknowns", [])), "cached": True,
        "binding_id": None, "saved": False, "sections": [authorized[item] for item in order],
        "selection_version": version, "recovery": True, "citation_groups": groups,
        "retrieval": "只恢复原文引用，原稿未改写",
        "revision_context": [{**item, "position": positions[item["revision_id"]],
                              "citation": order.index(item["revision_id"]) + 1} for item in plan.context],
        "baseline": {"title": point.name, "explanation": point.content, "sections": current["sections"],
                     "point_revision_id": point.id, "binding_version": current["binding_version"]},
    }
    return LocalRenewal(result, generation, key, stamp, {}, tuple(order), plan.roles.supplements), witnesses
