"""Structural roles shared by graph extraction, evidence and rule comparison."""

import re
import unicodedata
from dataclasses import dataclass

_MARKUP = re.compile(r"^(?:>\s*)*(?:(?:[-*+] |\d+[.)、]\s*)|\[[ xX]\]\s*)*")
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
_END = re.compile(r"[。；;！？!?]+")
_DECORATION = re.compile(r"^[:\s|-]+$")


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


def fragments(text):
    for line in text.splitlines():
        if metadata(line) or heading(line):
            continue
        cells = cells_of(line)
        qualifier = re.sub(r"\s+", "", cells[0].strip("* ").casefold()) if len(cells) > 1 else ""
        for index, cell in enumerate(cells):
            for part in _END.split(cell):
                raw = part.strip()
                plain = _MARKUP.sub("", unicodedata.normalize("NFKC", raw).casefold()).strip("* ")
                if plain:
                    yield Fragment(
                        raw, re.sub(r"\s+", "", plain), len(cells) > 1 and index == 0, qualifier if index else ""
                    )
