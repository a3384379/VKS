"""Keep generated association titles separate from their Markdown body."""

import re
import unicodedata

from markdown_it import MarkdownIt

# The parking formula catalog names this rule “月固定数×月数”. The
# monthly-card billing rules express the same calculation as fixed price
# multiplied by renewal months. Match the complete expressions only.
_PARKING_MONTHLY_FIXED = ("月固定金额×月数", "月固定数×月数")
DETAIL_LOSS_PREFIX = "预览遗漏了原关联的关键细节"


def preserve_formulas(instruction: str) -> bool:
    return bool(re.search(r"(?:保留|沿用|不要删(?:除)?|别删)[^，。；,;\n]{0,24}(?:公式|计算式)", instruction))


def formula_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\[\d+\]|\*{2,}|[`$\s]", "", text)
    return text.replace(r"\times", "×").replace(r"\div", "÷").translate(str.maketrans("*−", "×-"))


def _row_codes(line: str):
    """Accept a dedicated code cell or inline code before the formula label."""
    if "|" not in line:
        return set()
    return {
        code for match in re.finditer(r"(?:^|\|)\s*(?:`([0-9]{5,8})`|([0-9]{5,8})(?=\s*\|))", line)
        if (code := match[1] or match[2])
    }


def formula_anchors(body: str) -> dict[str, str]:
    """Extract identifiable formula codes and symbolic expressions from a working draft."""
    anchors = {}
    formula_level = None
    for line in body.splitlines():
        if heading := re.match(r"^(#{1,6})\s+(.*)", line):
            level = len(heading[1])
            if formula_level is not None and level <= formula_level:
                formula_level = None
            if re.search(r"公式|计算式", heading[2]):
                formula_level = level
            continue
        if formula_level is not None or re.search(r"公式|计算式|[×÷]", line):
            for code in sorted(_row_codes(line)):
                anchors[code] = code
        # Keep calculation cells and explicitly delimited inline expressions;
        # prose surrounding them is free to change during revision.
        segments = line.split("|") if line.lstrip().startswith("|") else re.findall(r"\*\*([^*]+)\*\*|`([^`]+)`|\$([^$]+)\$", line)
        for segment in segments:
            text = segment if isinstance(segment, str) else next(part for part in segment if part)
            for part in re.split(r"[，。；：,;:]", text):
                part = part.strip()
                key = formula_key(part).rstrip(".")
                if len(key) <= 120 and re.search(r"[\w)]+(?:[×÷=]|(?<=\))-(?=[a-z]+\())[\w(]+", key):
                    anchors[key] = part
    return anchors


def contains_formula(text: str, key: str) -> bool:
    if key.isascii() and key.isdigit():
        return bool(re.search(rf"(?<![0-9]){key}(?![0-9])", text))
    if key in _PARKING_MONTHLY_FIXED:
        return any(
            (match.start() == 0 or text[match.start() - 1] not in "×÷+-/")
            and (match.end() == len(text) or text[match.end()] not in "×÷=+-/")
            for expression in _PARKING_MONTHLY_FIXED
            for match in re.finditer(r"[([{]*" + re.escape(expression) + r"[)\]}]*", text)
        )
    if not key.endswith((")", "]")):
        # Do not count a shorter expression if it is followed by an operator,
        # since that would accept an added multiplier or another operand.
        return bool(re.search(re.escape(key) + r"(?![×÷=])", text))
    return key in text


def reassociation_detail_loss(baseline: str, candidate: str, instruction: str) -> str | None:
    """Identify substantial loss locally without sending the old text to the model."""
    clauses = re.split(r"[，。；,;\n]", instruction)
    for clause in clauses:
        if re.search(r"不要|不得|不应|别|避免", clause):
            continue
        if re.match(
            r"^\s*(?:请|帮我|把|本次|这次|需要|适当|尽量|仅|直接)*\s*"
            r"(?:精简|缩短|压缩(?:正文|篇幅|到|至|成)|只保留|删减|删(?:除|掉)(?:旧稿|原稿|正文|原关联))",
            clause,
        ):
            return None
    old_size = len(baseline.strip())
    new_size = len(candidate.strip())
    # Replacing a formula table with unrelated prose can increase text length.
    # Formula identifiers are checked independently of the size heuristic.
    old_codes = [code for code in formula_anchors(baseline) if code.isascii() and code.isdigit()]
    normalized = formula_key(candidate)
    dropped_codes = [code for code in old_codes if not contains_formula(normalized, code)]
    missing_formulas = len(dropped_codes) >= 2 and 2 * len(dropped_codes) >= len(old_codes)
    # Keeping a list of codes while replacing the actual calculations with prose
    # is a common silent regression, including for long replacement drafts.
    def calculation_rows(text):
        rows = set()
        for line in text.splitlines():
            if "|" not in line or not re.search(r"[\w)]\s*[×÷*＝=]\s*[\w(]", line.replace("**", "")):
                continue
            # An optional category column or a code followed by a label does not
            # change the calculation. Avoid treating sample amounts as codes.
            rows.update(_row_codes(line))
        return rows

    before_rows = calculation_rows(baseline).intersection(old_codes)
    lost_rows = before_rows - calculation_rows(candidate)
    if (not missing_formulas and len(lost_rows) >= 2 and 2 * len(lost_rows) >= len(before_rows)
            and not re.search(r"改为文字|不用表格|去掉表格|改成列表", instruction)):
        return (f"{DETAIL_LOSS_PREFIX}。有 {len(lost_rows)} 个编码缺少原有计算表行"
                f"（例如 {'、'.join(sorted(lost_rows)[:4])}）。请核对计算式、单位与适用条件。")
    if not missing_formulas and (old_size < 800 or 10 * new_size > 7 * old_size):
        return None
    old_rows = len(re.findall(r"(?m)^\s*\|[^\n]+", baseline))
    new_rows = len(re.findall(r"(?m)^\s*\|[^\n]+", candidate))
    old_sections = len(re.findall(r"(?m)^#{1,6}\s", baseline))
    new_sections = len(re.findall(r"(?m)^#{1,6}\s", candidate))
    missing_tables = old_rows >= 6 and 5 * new_rows <= 3 * old_rows
    missing_sections = old_sections >= 5 and 5 * new_sections <= 3 * old_sections
    if not (missing_formulas or missing_tables or missing_sections):
        return None
    details = (
        f"，遗漏 {len(dropped_codes)} 个公式编码（例如 {'、'.join(dropped_codes[:4])}）"
        if missing_formulas else "，业务小节或表格有明显减少"
    )
    return (
        f"{DETAIL_LOSS_PREFIX}。正文从 {old_size} 字符缩到 {new_size} 字符{details}。"
        "请重新生成并补齐当前资料支持的细节。"
    )


def number_module_sections(body: str) -> str:
    """Number plain top-level ATX sections only. Leave custom outlines and examples intact."""
    lines = body.splitlines(keepends=True)
    sections = []
    for token in MarkdownIt("commonmark").parse(body):
        if token.type != "heading_open" or token.level or token.tag != "h2":
            continue
        i = token.map[0]
        match = re.match(r"^( {0,3}##[ \t]+)(\S.*)", lines[i])
        if not match:
            return body
        title = match[2].strip().rstrip("#").strip()
        if title in {"依据", "参考资料", "参考文献", "引用来源", "引用依据", "来源"}:
            break
        if re.match(r"(?:第|[一二三四五六七八九十百]+[、.．：: ]|[（(]|[0-9]+[、.．)） ]|[A-Z][.)] )", title):
            return body
        sections.append((i, match.end(1)))
    if not 2 <= len(sections) <= 99:
        return body
    digits = " 一二三四五六七八九"
    for n, (i, start) in enumerate(sections, 1):
        tens, units = divmod(n, 10)
        label = (digits[tens] if tens > 1 else "") + ("十" if tens else "") + (digits[units] if units else "")
        lines[i] = lines[i][:start] + label + "、" + lines[i][start:]
    return "".join(lines)


def normalize_citation_order(body, revisions):
    """Collapse duplicate IDs while preserving numbers in code and link syntax."""
    unique = list(dict.fromkeys(revisions))
    if len(revisions) == len(unique):
        return body, unique
    mapping = [unique.index(rid) + 1 for rid in revisions]
    matches = list(re.finditer(r"\[([0-9]+)\]", body))
    if not matches:
        return body, unique

    # Match text-token positions without rewriting code, destinations or link labels.
    # A reference definition can change Markdown parsing when its label changes.
    # Reject ambiguous numbering rather than editing any link in that case.
    serial = iter(range(len(matches)))
    marked = re.sub(r"\[([0-9]+)\]", lambda _: f"[{next(serial)}]", body)
    positions = list(prose_numbers(marked))
    if any(len(n) > 8 or int(n) >= len(matches) for n in positions):
        raise ValueError("ambiguous citation numbering")
    offsets = [int(n) for n in positions]
    if [matches[i][1] for i in offsets] != list(prose_numbers(body)):
        raise ValueError("ambiguous citation numbering")
    result, expected, start = [], [], 0
    for i in offsets:
        match = matches[i]
        raw = match[1].lstrip("0")
        if match.start() < start or not raw or len(raw) > 2 or int(raw) > len(mapping):
            raise ValueError("invalid citation number")
        number = str(mapping[int(raw) - 1])
        result.extend((body[start:match.start()], f"[{number}]"))
        start = match.end()
        expected.append(number)
    result.append(body[start:])
    rewritten = "".join(result)
    if list(prose_numbers(rewritten)) != expected:
        raise ValueError("ambiguous citation numbering")
    return rewritten, unique


def prose_numbers(body):
    """Yield numbered Markdown prose citations, excluding code and links."""
    if not re.search(r"\[\d+\]", body):
        return
    for block in MarkdownIt("commonmark").parse(body):
        link_depth = 0
        for token in block.children or []:
            if token.type == "link_open":
                link_depth += 1
            elif token.type == "link_close":
                link_depth -= 1
            elif token.type == "text" and not link_depth:
                yield from re.findall(r"\[([0-9]+)\]", token.content)


def has_unmapped_citations(body: str, count: int) -> bool:
    for number in prose_numbers(body):
        digits = number.lstrip("0")
        if not digits or len(digits) > 2 or int(digits) > count:
            return True
    return False


def association_body_without_title(body: str, title: str, *aliases: str) -> str:
    """Remove only leading standalone titles, preserving the remaining bytes.

    This is for newly generated associations, never imported documents, saved
    revisions or historical previews. Content headings and later mentions stay.
    """
    parser = MarkdownIt("commonmark")

    def text_key(value):
        inline = parser.parseInline(value)[0]
        # Images and raw HTML may contain information beyond their visible title.
        if any(token.type in {"image", "html_inline"} for token in inline.children or []):
            return None
        text = "".join(token.content for token in inline.children or [] if token.type in {"text", "code_inline"})
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()

    titles = {key for value in (title, *aliases) if value and (key := text_key(value))}
    if not titles:
        return body
    lines = body.splitlines(keepends=True)
    index, end = 0, 0
    while index < len(lines):
        while index < len(lines) and not lines[index].strip():
            index += 1
        if index == len(lines):
            break
        line = lines[index].rstrip("\r\n")
        # Indented code and fenced blocks are content, even if they name a title.
        if line.expandtabs(4).startswith("    "):
            break
        heading = re.fullmatch(r" {0,3}#{1,6}(?:[ \t]+(.*))?", line)
        candidate = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1] or "") if heading else line.strip()
        key = text_key(candidate)
        if not key or re.sub(r"^(?:文档标题|关联标题|标题):", "", key) not in titles:
            break
        index += 1
        if not heading and index < len(lines) and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", lines[index].rstrip("\r\n")):
            index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1
        end = index
    return "".join(lines[end:]) if end else body


def visible_evidence(text):
    # Imported relative destinations resolve against another document.
    # Preserve their labels and let the Studio citation open the original.
    return re.sub(r"(?<!!)\[([^\]\n]+)\]\((?!https?://|mailto:)[^()\n]*\)", r"\1", text)
