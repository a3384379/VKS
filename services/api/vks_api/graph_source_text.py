"""Structural roles shared by graph extraction, evidence and rule comparison."""

import re
import unicodedata
from dataclasses import dataclass

_MARKUP = re.compile(r"^(?:>\s*)*(?:(?:[-*+] |\d+(?:\.(?!\d)|[)、])\s*)|\[[ xX]\]\s*)*")
# Generated checklists and pasted task receipts have explicit routing fields.
# Only recognize a field at a structural boundary, never a keyword in prose.
_ROUTING = re.compile(
    r"^(?:(?:缺口编号|分析项编号|资料依据|模块键|缺口清单|项目闭环状态|核对进度|补充进度|核实状态|定位标识"
    r"|(?:\S+\s+)?原型定位标识)(?=\s|[:：·`]|$)"
    r"|(?:处理结果|处理状态)[:：\s]*(?:待验证|待补资料|已核实|已补齐)"
    r"|(?:目标|场景|模块|步骤|定位)(?:[:：\s]+).*(?:[·•]|\b(?:step|scenario|module|transition|effect|impact|data_object)\s+`|\x60[^\x60]+\x60\s*$))",
    re.IGNORECASE,
)
_CELL = re.compile(r"(?<!\\)\|")
_DECORATION = re.compile(r"^[:\s|-]+$")
_CLAUSE = re.compile(r"([^。；;！？!?]+)([。；;！？!?]*)")
_ASK = re.compile(r"(?:^|[，,：:])(?:问[:：]|请问|为什么|为何|如何|怎样|怎么|能否|可否|是否|什么情况下)|[吗呢]$")
_PENDING = re.compile(r"^(?:待.{0,8}(?:确认|核实|补充|验证)|尚待|待定|未确认|待办|需.{0,6}确认[:：]|TODO\b)", re.IGNORECASE)
_REVISION = re.compile(
    r"(?:章节|文档|资料|原文)?(?:修订(?:编号|版本|号)?|版本号|revision(?:_id)?)"
    r"[：:\s`]*[0-9a-f]{8}(?:[0-9a-f-]{4,56})?", re.IGNORECASE,
)
_LINK = re.compile(r"!?\[[^\]]*\]\s*\([^)]*\)|(?:file:/+|https?://)\S+|[A-Za-z]:[\\/]\S+")


def non_fact(text):
    """Classify navigation and unresolved notes without altering the stored quote."""
    plain = _MARKUP.sub("", text.strip()).strip("* ")
    if _PENDING.match(plain):
        return "pending"
    residue = _REVISION.sub("", _LINK.sub("", plain))
    if residue != plain and not re.search(r"\w{2}", residue):
        return "navigation" if _LINK.search(plain) else "metadata"
    if metadata(plain):
        return "metadata"
    return None


def statements(text, *, include_questions=False):
    """Keep delimiters until question/answer roles have been distinguished."""
    for match in _CLAUSE.finditer(text):
        body, punctuation = match.groups()
        plain = _MARKUP.sub("", body.strip()).strip("* ")
        if not plain:
            continue
        if not include_questions and (
            "？" in punctuation or "?" in punctuation or _ASK.search(plain)
        ):
            continue
        yield body


def routing(line):
    plain = _MARKUP.sub("", line.strip()).strip("| ").replace("**", "").strip()
    return bool(_ROUTING.match(plain))


def metadata(line):
    return routing(line) or bool(_DECORATION.fullmatch(line.strip()))


def heading(line):
    return bool(re.match(r"^#{1,6}\s", line.lstrip()))


def informative(text):
    return any(line.strip() and not (metadata(line) or heading(line)) for line in text.splitlines())


def at_metadata_line(text, start):
    """An extraction can begin in the middle of a routing field."""
    end = text.find("\n", start)
    line = text[text.rfind("\n", 0, start) + 1 : None if end < 0 else end]
    return metadata(line) or heading(line)


@dataclass(frozen=True)
class Fragment:
    original: str
    normalized: str
    topic: bool
    qualifier: str = ""


def cells_of(line):
    return _CELL.split(line.strip().strip("|"))


def fragments(text, *, include_questions=False):
    for line in text.splitlines():
        if metadata(line):
            continue
        if heading(line):
            # An explicit conditional rule can be a heading. A topic alone cannot.
            line = re.sub(r"^#{1,6}\s+", "", line.lstrip())
            if not re.search(r".{2,}(?:允许|可以|必须|禁止|不得|不能|不允许).{2,}", line):
                continue
        cells = cells_of(line)
        qualifier = re.sub(r"\s+", "", cells[0].strip("* ").casefold()) if len(cells) > 1 else ""
        for index, cell in enumerate(cells):
            for part in statements(cell, include_questions=include_questions):
                raw = part.strip()
                plain = _MARKUP.sub("", unicodedata.normalize("NFKC", raw).casefold()).strip("* ")
                if plain:
                    yield Fragment(
                        raw, re.sub(r"\s+", "", plain), len(cells) > 1 and index == 0, qualifier if index else ""
                    )
