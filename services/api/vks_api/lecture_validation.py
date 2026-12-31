"""Validate visible lecture units and locate missing support without changing the source."""

import re
from dataclasses import dataclass

from markdown_it import MarkdownIt

from .association_lineage import heading

RULE = "lecture-units-v2"
REFERENCES = {"参考", "引用", "来源", "依据", "参考资料", "参考文献", "引用清单", "参考来源", "引用来源", "引用依据", "来源清单"}
STRUCTURE = {
    "概述", "说明", "用途", "功能说明", "功能定位", "适用范围", "适用条件", "操作", "步骤", "操作步骤", "步骤说明",
    "使用方法", "核对方法", "前提", "前置条件", "注意事项", "操作说明", "操作流程", "入口", "结果", "预期结果",
    "前提条件", "使用场景", "入口位置", "界面", "核对", "核对结果", "核对步骤", "确认结果", "操作前",
    "操作前核对", "操作后", "核对要点", "结果核对", "结果确认", "边界", "操作边界", "资料边界", "资料限制",
    "异常", "异常处理", "常见异常处理", "异常核对", "常见问题", "处理异常", "反馈", "资料缺口", "未证实事项",
    "操作结果", "结果核验", "异常情况", "限制", "示例", "例外", "业务规则", "页面说明", "使用说明",
}
NAVIGATION = {"返回目录", "回到目录", "返回顶部", "上一页", "下一页", "返回上级", "上一节", "下一节"}
MARKER = re.compile(r"\[([0-9]+)\]")


@dataclass(frozen=True)
class Gap:
    line: int
    claim: str
    trailing: bool = False


SCOPE = re.compile(
    r"禁|不得|不许|不可|不应|不能|不适用|专用|违规|下面|仅|只限|只适用|限于|限制|前提|条件|假如|若|如果|以下|下列|如下|上述|例外|除外|除非|"
    r"错误示例|反例|错误操作|警告|弃用|失效|注意事项|特别说明|适用范围|"
    r"^(?:注[意释]?\d*[:：]|备注|但|否则|补充说明)|[:：]$|"
    r"\b(?:not|no|never|only|if|unless|except|example|forbidden|prohibited|deprecated|warning|note|however|but)\b",
    re.IGNORECASE,
)


def _standalone(blocks, index, line, raw):
    """Only a self-contained claim can be replaced or moved out of the body."""
    inline = blocks[index]
    start, end = inline.map
    statement = line.strip(" *\t_")
    if (blocks[index - 1].type != "paragraph_open" or end != start + 1
            or "|" in raw[start] or SCOPE.search(statement)
            or not statement.endswith(("。", "！", "？", ".", "!", "?"))):
        return False
    # A complete sentence before a list may still be its only qualifier.
    # Use the parsed block boundary, including blank lines and ordered lists.
    if inline.level == 1:
        following = blocks[index + 2] if index + 2 < len(blocks) else None
        return not (following and (following.type in {"bullet_list_open", "ordered_list_open", "blockquote_open"}
                                   or following.map and "|" in raw[following.map[0]]))
    # Block quotes, nested items and list parents can qualify their siblings.
    return (inline.level == 3 and blocks[index - 2].type == "list_item_open"
            and not any(part.strip() for part in raw[end:blocks[index - 2].map[1]]))


def inspect_lecture(text, chosen):
    """Return citation groups and repairable omissions. Ambiguous markup fails closed."""
    if not chosen or len(set(chosen)) != len(chosen) or re.search(r"\r(?!\n)", text):
        return [], []
    expected = {str(i) for i in range(1, len(chosen) + 1)}
    paragraphs, gaps = [], []
    hidden = None
    raw = text.split("\n")
    blocks = MarkdownIt("commonmark").parse(text)
    for i, block in enumerate(blocks):
        if block.type in {"code_block", "fence", "html_block"} and block.content.strip():
            return [], []
        if block.type != "inline":
            continue
        is_title = blocks[i - 1].type == "heading_open"
        if is_title and hidden is not None and int(blocks[i - 1].tag[1:]) <= hidden:
            hidden = None
        # MarkdownIt decodes escapes and character entities before returning text
        # tokens. Never let that conversion manufacture a citation.
        if re.search(r"\\[\[\]]|&(?:#\w+|lbrack|rbrack|lsqb|rsqb);", block.content, re.IGNORECASE):
            return [], []
        lines = [""]
        prose = [""]
        markers = [[]]
        linked = False
        for token in block.children or []:
            if token.type in {"link_open", "link_close"}:
                linked = token.type == "link_open"
            elif token.type in {"softbreak", "hardbreak"}:
                lines.append("")
                prose.append("")
                markers.append([])
            elif token.type in {"html_inline", "image"}:
                return [], []
            elif token.type in {"code_inline", "text"}:
                numbers = MARKER.findall(token.content)
                if numbers and (linked or token.type == "code_inline" or set(numbers) - expected):
                    return [], []
                markers[-1].extend(numbers)
                lines[-1] += token.content
                if token.type == "text":
                    prose[-1] += token.content
        for offset, (line, body, numbers) in enumerate(zip(lines, prose, markers, strict=True)):
            line = line.strip()
            label = heading(line.strip(" ：:"))
            if label in REFERENCES:
                hidden = int(blocks[i - 1].tag[1:]) if is_title else 6
                continue
            structural = is_title and all(
                part in STRUCTURE for part in re.split("[与和及、]", label.removeprefix("如何"))
            )
            if not line or structural or label in NAVIGATION:
                continue
            visible = MARKER.sub("", body).strip(" ：:。")
            if not any(letter.isalpha() for letter in visible) or visible in REFERENCES:
                return [], []
            if MARKER.match(line) or re.split("[：:]", line, 1)[0].strip() in REFERENCES:
                return [], []
            if hidden is not None:
                if not numbers:
                    return [], []
                continue
            if not numbers:
                if not _standalone(blocks, i, line, raw):
                    return [], []
                gaps.append(Gap(block.map[0] + offset, line))
                continue
            # A trailing assertion cannot use the preceding claim's number.
            if MARKER.findall(line) != numbers:
                return [], []
            tail = MARKER.split(line)[-1].strip().lstrip(" ：:。")
            if re.search(r"\w", tail):
                if not _standalone(blocks, i, tail, raw):
                    return [], []
                gaps.append(Gap(block.map[0] + offset, tail, trailing=True))
            # A title may make a supported claim but cannot satisfy body coverage.
            if not is_title:
                paragraphs.append(numbers)
    return paragraphs, gaps


def lecture_citations(text, chosen):
    groups, gaps = inspect_lecture(text, chosen)
    if not groups or gaps or {n for group in groups for n in group} != {str(i + 1) for i in range(len(chosen))}:
        return []
    return groups
