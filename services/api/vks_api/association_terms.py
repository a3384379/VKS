"""Local names for API fields. A glossary is not evidence of a business rule."""

import re
from collections import defaultdict

from markdown_it import MarkdownIt
from sqlalchemy import select

from .models import Revision

_FIELD = re.compile(r"\b[a-zA-Z][A-Za-z0-9]*\b", re.ASCII)
_PAIR = re.compile(
    r"(?m)(?:^|[、：:（(\t|]|按|和|与|选择)"
    r"([一-龥]{2,16})[ \t]+\x60?([a-zA-Z][A-Za-z0-9]*)\x60?(?=$|[ \t，,。；;、|一-龥])"
)
_UNSAFE = re.compile(r"不|否|非|改为|作废|撤销|错误|示例|旧版|失效|假设|假如|拟议|待确认|误写|废弃|弃用|曾用|废止|反例|过期|停用|已删除|已取消|撤回|误用|[？?]")


_RETRACTED = re.compile(
    r"示例|错误|撤回|废止|旧版|失效|撤销|作废|反例|过期|停用|弃用|已删除|假如|拟议|"
    r"不得使用|不再|以上.{0,10}不|上一条|本条.{0,10}不|以下.{0,8}不|未生效|待确认"
)


def noun(code):
    # Identify the noun, never remove type information from a calculation
    # or treat an object list as a list of IDs.
    return re.sub(r"(?:Ids?|List)$", "", code)


def declarations(text, names):
    from .association_lineage import evidence_body

    # The surrounding scope, table status and any trailing contradiction
    # are part of the evidence. Ignore examples, HTML, quotes and code.
    if not any(noun(m[2]) in names for m in _PAIR.finditer(text)):
        return
    headings = {}
    filtered = evidence_body(text).splitlines()
    tokens = MarkdownIt("commonmark").parse(text)
    for i, token in enumerate(tokens):
        if token.type == "heading_open":
            level = int(token.tag[1:])
            headings = {k: v for k, v in headings.items() if k < level}
            headings[level] = tokens[i + 1].content
        if (token.type != "inline" or token.level != 1 or tokens[i - 1].type != "paragraph_open"
                or any(_RETRACTED.search(h) for h in headings.values())
                or any(c.type == "html_inline" for c in token.children or ())):
            continue
        if not token.map:
            continue
        block = "\n".join(filtered[token.map[0]:token.map[1]])
        if not any(k in block for k in names):
            continue
        if (i >= 4 and tokens[i - 3].type == "inline" and tokens[i - 4].type == "paragraph_open"
                and _RETRACTED.search(tokens[i - 3].content[-60:])):
            continue
        if (i + 3 < len(tokens) and tokens[i + 2].type == "paragraph_open"
                and re.match(r"^(?:但|以上|上一|上述|本|此|该|注|备注|前述|已|字段|例外)", tokens[i + 3].content)
                and _RETRACTED.search(tokens[i + 3].content[:60])):
            continue
        if _RETRACTED.search(block) and not block.lstrip().startswith("|"):
            continue
        for line in block.splitlines():
            if _RETRACTED.search(line):
                continue
            for match in _PAIR.finditer(line):
                label, code = match.groups()
                if noun(code) not in names or re.search(
                        r"拒绝|允许|支持|设置|再|提交|所选|说明|要求|包含|使用|取|优先|中的|的|并|按|传|有|选择|以及", label):
                    continue
                start = max(line.rfind(c, 0, match.start()) for c in "。；;")
                end = re.search(r"[。；;]", line[match.end():])
                stop = match.end() + end.start() if end else len(line)
                sentence = line[start + 1:stop]
                if (_UNSAFE.search(sentence) or "[" in sentence or "]" in sentence
                        or any(not re.fullmatch(r"[A-Za-z0-9_./-]+", span) for span in re.findall(r"\x60([^\x60]*)\x60", sentence))):
                    continue
                yield code, label


def needs_terms(point, stable):
    return stable and point and "请求" in point.content and "拒绝" in point.content


def terminology(s, pid, point, stable, authorized):
    """Read explicit label/identifier pairs only inside the same selected package.

    The caller supplies the model-authorized view, never a project-wide
    text query. Neither labels nor matching passages are included in prompts.
    Ambiguous mappings are discarded, with no fuzzy or cross-package lookup.
    """
    if not needs_terms(point, stable) or stable not in authorized:
        return ()
    primary = s.get(Revision, stable)
    package = primary.metadata_json.get("material_package_id")
    if not package:
        return ()
    codes = {w for line in primary.content.splitlines() if "拒绝" in line
             for w in _FIELD.findall(line) if w[0].islower() and re.search("[A-Z]", w) and noun(w)}
    names = {noun(w) for w in codes}
    if not names:
        return ()
    signal = re.compile("|".join(re.escape(n) for n in sorted(names)))
    candidates = [rid for rid, row in authorized.items() if signal.search(row["content"])]
    terms = defaultdict(set)
    declared = set()
    for start in range(0, len(candidates), 256):
        for rid, meta in s.execute(select(Revision.id, Revision.metadata_json).where(
                Revision.project_id == pid, Revision.id.in_(candidates[start:start + 256]))):
            if meta.get("material_package_id") != package:
                continue
            row = authorized[rid]
            if _RETRACTED.search(row.get("name", "")):
                continue
            for key, label in declarations(row["content"], names):
                # Unrequested siblings (e.g. a singular selector in an
                # unrelated form) cannot supply a plural's declaration.
                if not (key in codes or noun(key) in codes
                        or key.endswith("Id") and noun(key) + "List" in codes):
                    continue
                terms[noun(key)].add(label)
                declared.add(key)
    # An identifier names the element of an explicitly declared list.
    # Never infer plural IDs or interchange a collection and an ID field.
    return tuple(sorted(
        (code, next(iter(terms[noun(code)]))) for code in codes
        if len(terms[noun(code)]) == 1
        and (code in declared or code.endswith("List") and noun(code) + "Id" in declared)
    ))
