"""Derive writing scope from the existing locator without changing binding identity."""

import re
from itertools import pairwise
from urllib.parse import unquote

# Common actions only identify the operation together with its enclosing form.
_GENERIC = {
    "确定",
    "确认",
    "提交",
    "保存",
    "取消",
    "删除",
    "新增",
    "添加",
    "编辑",
    "查询",
    "导出",
    "查看",
    "详情",
    "返回",
    "关闭",
    "搜索",
    "修改",
    "下一步",
    "add",
    "save",
    "ok",
    "submit",
}


def focus_for(form):
    target = form.target
    path = unquote(re.split(r"[?#]", target.route, 1)[0])
    parts = path.split("/")
    stem = re.sub(r"\.html?$", "", parts[-1], flags=re.IGNORECASE)
    segments = stem.split("__")
    component = len(parts) > 1 and parts[-2] == "components"
    level = "module" if form.context.scope == "module" or target.selector == "body" else "control"
    if component and level == "module":
        level = "component"
    focus = {"level": level}
    if component:
        focus["component"] = segments[-1]
        # The flattened route gives us a lookup hint, never proof of behaviour.
        if "components" in segments[1:-1]:
            focus["page_key"] = segments[segments.index("components", 1) - 1]
    elif stem and stem.casefold() not in {"page", "index", "main", "home", "view"}:
        focus["page_key"] = stem
    return focus


def focus_query(form):
    focus = focus_for(form)
    if focus["level"] == "module":
        return form
    # Sibling labels can be different operations, even opposite ones.
    terms = (form.context.section_title, focus.get("page_key"), focus.get("component"))
    context = form.context.model_copy(
        update={
            "nearby_labels": [],
            "section_title": " ".join(filter(None, terms)),
        }
    )
    return form.model_copy(update={"context": context})


def _contains(text, phrase):
    if phrase.isascii() and phrase.isidentifier():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(phrase) + r"(?![a-z0-9_])", text))
    return phrase in text


def focused_rows(form, rows, protected=()):
    """Prefer action AND owner over a shared verb, title or adjacent operation.

    Work only on already readable candidates. Keep pinned revisions for full
    source checks, including prior drafts and user-selected evidence.
    """
    focus = focus_for(form)
    if focus["level"] == "module" or not rows:
        return rows
    label = form.target.label.split(" · ")[0].strip().casefold()
    subject = re.sub(r"^(?:请选择|请输入|请填写|点击)", "", label) or label
    names = {subject}
    if focus["level"] == "component" and focus.get("component"):
        names.add(focus["component"].casefold())
    hints = {
        word.strip().casefold()
        for word in (
            form.context.page_title.split(" · ")[0],
            form.context.section_title,
            focus.get("page_key", ""),
            focus.get("component", ""),
        )
        if len(word.strip()) > 1
    } - names
    generic = subject in _GENERIC or len(subject) < 2
    ranked = []
    for row in rows:
        body = (row["name"] + "\n" + row["content"]).casefold()
        text = row["document_name"].casefold() + "\n" + body
        direct = any(_contains(body, n) for n in names if n)
        context = any(_contains(text, hint) for hint in hints)
        score = 3 if direct and context else 2 if direct and not generic else 1 if context else 0
        ranked.append((score, row))
    ranked.sort(key=lambda pair: -pair[0])
    best = ranked[0][0]
    # Without a literal match preserve some semantic recall (aliases, API names).
    # An explicit writing direction can introduce another relevant subject.
    directed = bool(getattr(form, "instruction", "").strip())
    threshold = best if best >= 2 and not directed else 0
    limit = 12 if directed else 8 if best >= 2 else 4
    chosen = [row for score, row in ranked if score >= threshold and row["revision_id"] not in protected]
    return [row for row in rows if row["revision_id"] in protected] + chosen[:limit]


def similar_text(body, others):
    """Compare substantial prose only, ignoring headings and citation numbers."""

    def shingles(value):
        value = re.sub(r"(?m)^#+.*$|\[\d+\]", "", value)
        value = re.sub(r"[\W_]+", "", value.casefold())
        return {value[i : i + 5] for i in range(len(value) - 4)} if len(value) >= 80 else set()

    own = shingles(body)
    if own:
        for other in others:
            peer = shingles(other)
            if peer and len(own & peer) >= 0.8 * max(len(own), len(peer)):
                return True
    return False


def retention_baseline(form, text):
    """Exclude clearly separate sibling actions from the structural loss check.

    Keep the original draft for comparisons and generation. Only narrow a
    multi-action table or outline with an exact target and distinct action labels.
    """
    if focus_for(form)["level"] != "control" or len(text) < 800:
        return text
    label = form.target.label.strip()
    if len(label) < 3 or label not in text:
        return text
    action = re.compile(
        r"^(?:开始|提交|创建|核对|审核|查看|修改|删除|取消|新增|导出|查询|下载|打印|撤回|确认|生成).{1,14}$"
    )
    lines = text.splitlines()
    drop = set()
    # Restrict pruning to explicitly named operations at the same heading depth.
    headings = [
        (i, len(m[1]), m[2].strip()) for i, line in enumerate(lines) if (m := re.match(r"^(#{2,6})\s+(.+)$", line))
    ]
    for pos, (_, depth, title) in enumerate(headings):
        if title != label:
            continue
        first = next((j + 1 for j in range(pos - 1, -1, -1) if headings[j][1] < depth), 0)
        end = next((j for j in range(pos + 1, len(headings)) if headings[j][1] < depth), len(headings))
        group = [(i, name) for i, level, name in headings[first:end] if level == depth]
        if len({name for _, name in group if action.fullmatch(name)}) >= 3:
            group.append((headings[end][0] if end < len(headings) else len(lines), ""))
            for (start, name), (stop, _) in pairwise(group):
                if action.fullmatch(name) and not any(label in line for line in lines[start:stop]):
                    drop.update(range(start, stop))
        break
    # Only peer rows within the same Markdown table can be unrelated.
    for match in re.finditer(r"(?m)(?:^[ \t]*\|.*(?:\n|$))+", text):
        table = match[0].splitlines()
        cells = [line.strip().split("|")[1].strip(" *`") for line in table]
        if label not in cells or len(set(filter(action.fullmatch, cells))) < 3:
            continue
        start = text.count("\n", 0, match.start())
        for i, name in enumerate(cells):
            if i > 1 and action.fullmatch(name) and label not in table[i]:
                drop.add(start + i)
    return "\n".join(line for i, line in enumerate(lines) if i not in drop)
