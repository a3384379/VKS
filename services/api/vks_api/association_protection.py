"""Local checks on old rules. No old text or inferred candidate is sent to a model."""

import re
from collections import defaultdict
from dataclasses import replace
from itertools import pairwise

from .association_equivalence import INSUFFICIENT, attached_requirement, equivalence_key
from .association_lineage import split_code_column
from .association_scope import _BACK_REFERENCE, table_parts
from .association_text import formula_key, prose_numbers, visible_evidence

# Rounding, units and precision sometimes follow the calculation as a
# separate sentence. They are part of the calculation, not general metadata.
_PRECISION = (
    r"取整|舍入|四舍五入|进一法|截尾|舍去小数|保留.{1,8}位|小数点后|"
    r"^[^,。;:]{0,12}单位(?:为|:)|^以.{1,12}为单位"
)
# Match normative statements and measurable limits, not bare chapter numbers.
_RULE = re.compile(
    r"必须|须|需(?!求|知)|方能|应当|务必|不得|严禁|允许|禁止|仅|无法|只适用|只(?:能|可|有)|不能|无需|不必|"
    rf"{INSUFFICIENT.pattern}|"
    r"请勿|切勿|只读|不得|无权|不(?:可|予|能|适用|支持|执行|允许|应|再)|未.{1,20}(?:前|时|不得|不能|不可)|"
    r"(?:前|后|时)[，,]|除非|除[^,，。；]{1,32}外|否则|如果|^若|超过|不足|上限|下限|至少|至多|最多|最少|"
    r"(?:大于|小于|高于|低于|少于|不超过|超过|≤|≥)[-+]?\d|"
    rf"有效期|适用范围|{_PRECISION}|"
    r"(?:限|超过|大于|小于|至少|至多|最多|最少)[〇零一二两三四五六七八九十百千万]+|"
    r"[$¥￥€£]\d|"
    r"条件|例外[:：]|例外情况|除外|前提|前需|后才|方可|错误示例|反例|公式|计算式|"
    r"\d+(?:\.\d+)?(?:[a-zA-Z%℃\u4e00-\u9fff])|(?:为|限)[-+]?\d+|"
    r"[\w)][×÷*=+<>≤≥≠/^−][\w(]|[\w)]-(?![a-z]{2,}\b)[\w(]|\b(?:must|never|unless|except|only|not|if|prohibited)\b", re.IGNORECASE,
)
_SCOPE = re.compile(
    r"必须|须|无法|禁止|不得|错误|反例|不适用|例外|除外|仅|只适用|如果|^若|前提|限于|不允许|^当.+时|^未.+时|"
    r"适用(?:范围|对象)[:：].|适用于|只限|不再生效|已(?:经)?(?:作废|废止|失效|撤销)|试运行|演练环境|测试环境|生产环境"
)
# A dependent statement cannot migrate to a different parent or be
# independently matched to another sentence or another source.
_INTRO = re.compile(
    r"^(?:仅限|仅适用|只适用|适用范围|适用对象|适用于|前提条件|以下|下列|如下|错误示例|反例)|"
    r"错误示例|均错误|均为错误|已作废|已废止|已失效"
)
_FOLLOWUP = re.compile(
    rf"^(?:{_BACK_REFERENCE}|注[释意]?[:：]|备注[:：]|但|例外|否则|除非)|"
    rf"除外$|{_PRECISION}|已作废|已废止|已失效|不成立|"
    r"(?:按|以).{1,24}(?:为准|计算|计量)$"
)
_PREFIX = re.compile(r"^(?:[ \t]*(?:>[ \t]?|(?:[-+*]|[0-9]{1,9}[.)])[ \t]+))+")
_QUOTED_HEADING = re.compile(r"\*\*.+\*\* \[\d+\]")
_CITATION = re.compile(r"\[([0-9]{1,5})\]")
_BOUNDARY = re.compile(r"[。！？；;](?:\s*\[\d+\])*")
# Writing advice and statements of missing documentation do not assert a
# business rule. Never discard a separate requirement following that caveat.
_GAP = re.compile(r"^(?:现有|当前|已有)?(?:依据|资料|原文|文档)(?:中)?(?:未说明|未明确|未给出|没有说明|未提及)")
_WRITING = re.compile(r"^[^,，。]{0,24}不应仅凭[^,，。]+(?:补写|推断|推定)[^,，。]*$")
_GUARD = re.compile(r"必须|不得|禁止|不能|只(?:能|有|可)|仅限|不可|否则|除外|例外|允许|\d|[×÷=<>≤≥≠]")


def _key(text):
    """Allow only bounded rewrites; no bag-of-words, substrings or fuzzy acceptance."""
    text = formula_key(text.strip())
    if re.search(r"[×÷=<>≤≥≠/+^]", text):
        return text
    # Bind both sides of a conditional. "If A then B" does not match
    # "Only if A then B", or a source that supplies A and B separately.
    text = re.sub(r"^(?:若|如果)([^,]+),则?", r"如果\1,", text)
    text = re.sub(r"^当([^,]+)时,", r"如果\1,", text)
    text = re.sub(r"(?<![不未])(?:至多|最多|不得超过)(?=\d)", "至多", text)
    text = re.sub(r"(?<![不未])(?:至少|最少|不得少于)(?=\d)", "至少", text)
    text = re.sub(r"(?<!不)(?:禁止|不得|严禁|不允许)", "禁止", text)
    text = re.sub(r"(?<![不未])大于(?=\d)", "超过", text)
    text = text.replace("不需要", "无需").replace("不必", "无需").replace("务必", "必须")
    return text


def _clauses(line):
    keep_questions = "？" in line and INSUFFICIENT.search(line)
    start = 0
    for boundary in _BOUNDARY.finditer(line):
        # A question about an unstated prerequisite is not an assertion.
        # Keep its marker even when we later join the two halves of the rule.
        keep = keep_questions and boundary[0][0] == "？"
        yield line[start:boundary.start()] + (boundary[0] if keep else boundary[0][1:])
        start = boundary.end()
    if start < len(line):
        yield line[start:]


def _citations(block):
    """Tag occurrences, not numbers. An array index can equal a later citation."""
    markers = list(_CITATION.finditer(block))
    indices = iter(range(len(markers)))
    marked = _CITATION.sub(lambda _: f"[{next(indices)}]", block)
    refs = {}
    for position in prose_numbers(marked):
        if len(position) > 5 or int(position) >= len(markers):
            continue
        marker = markers[int(position)]
        # Markdown sees unquoted subscripts such as A[1]×B as prose too.
        left = block[max(0, marker.start() - 64):marker.start()]
        right = block[marker.end():marker.end() + 64]
        local = re.split(r"[。！？；;|\n]", left)[-1]
        if (re.search(r"[a-zA-Z_][a-zA-Z_0-9]*$", left)
                or (re.search(r"[×÷*+=<>≤≥≠/^−-]", local) and re.search(r"[\w)\]]$", local))
                or re.match(r"[ \t]*[×÷*+=<>≤≥≠/^−-]", right)):
            continue
        refs[position] = marker[1]
    return marked, markers, refs


def _clauses_with_sources(block, baseline):
    text = visible_evidence(split_code_column(block))
    markers, citations = [], {}
    if baseline and _CITATION.search(text):
        text, markers, citations = _citations(text)
    block_refs = frozenset(citations.values())
    lines = text.splitlines()
    header = ""
    for i, raw in enumerate(lines):
        line = _PREFIX.sub("", raw).strip()
        if not line or re.fullmatch(r"[|: \t-]+", line):
            continue
        is_row = line.startswith("|")
        if is_row and i + 1 < len(lines) and re.fullmatch(r"[|: \t-]+", lines[i + 1]):
            if markers:
                line = _CITATION.sub(lambda m: markers[int(m[1])][0], line)
            header = formula_key(line)
            continue
        if not is_row:
            header = ""
        refs = frozenset(citations[n] for n in _CITATION.findall(line) if n in citations)
        for clause in [line] if is_row else _clauses(line):
            numbers = frozenset(citations[n] for n in _CITATION.findall(clause) if n in citations)
            if markers:
                clause = _CITATION.sub(lambda m: "" if m[1] in citations else markers[int(m[1])][0], clause)
            if not clause.strip():
                continue
            if not numbers and len(refs) == 1:
                numbers = refs
            elif not numbers and len(block_refs) == 1:
                numbers = block_refs
            yield header, formula_key(clause) if is_row else _key(clause), numbers


def _numeric_row(header, key):
    if not key.startswith("|"):
        return False
    # Keep existing code protection. A small ordinal in a display-only
    # sequence column does not make the entire descriptive row a limit.
    if re.search(r"\|\d{5,8}\|", key):
        return True
    labels = header.split("|")
    return any(
        re.fullmatch(r"[-+]?\d+(?:\.\d+)?", cell)
        and (index >= len(labels) or labels[index] not in {"序号", "行号", "序", "#"})
        for index, cell in enumerate(key.split("|"))
    )


def _facts(block, qualified, *, baseline):
    """Keep dependent clauses and exceptions in their own whole source passage."""
    groups = []
    prefix = False
    for header, key, numbers in _clauses_with_sources(block, baseline):
        is_row = key.startswith("|")
        if (not qualified and not is_row and not _GUARD.search(key)
                and (_GAP.search(key) or _WRITING.search(key))):
            continue
        if (not is_row and groups and not groups[-1][0]
                and (prefix or _FOLLOWUP.search(key) or attached_requirement(groups[-1][1][-1], key))):
            groups[-1][1].append(key)
            groups[-1][2].update(numbers)
        else:
            groups.append((header, [key], set(numbers)))
            prefix = not is_row and bool(_INTRO.search(key))
    for header, parts, numbers in groups:
        key = "\n".join(parts)
        if (qualified or _RULE.search(header) or any(_RULE.search(p) for p in parts)
                or _numeric_row(header, key)):
            yield (header, key), frozenset(numbers)


def _rules(slot, *, baseline, all_clauses=False):
    introductions = set(slot.parents)
    name = _key(slot.name)
    scopes = {0: ((name,) if _SCOPE.search(name) else (), frozenset())}
    for i, block in enumerate(slot.blocks, 1):
        context, inherited = scopes[slot.parents[i - 1]]
        if i in introductions:
            label = _key(block).rstrip("。:")
            if _SCOPE.search(label):
                context = (*context, label)
                if baseline and _CITATION.search(block):
                    inherited = inherited.union(_citations(block)[2].values())
            scopes[i] = context, inherited
            continue
        for fact, numbers in _facts(block, all_clauses or bool(context), baseline=baseline):
            yield (context, fact), numbers | inherited, i


def _title(slot):
    from .association_grounding import section_heading

    return f"**{section_heading(slot)[3:].strip()}**"


def _rendered_scopes(baseline, required, index, mapped, reject):
    """Recover the attributed bold subheadings emitted by render_article.

    A bold paragraph is not sufficient. Require an exact generated title
    and a unique source whose own parent chain contains these same headings.
    Only link headings that actually precede a child from the same citation.
    """
    if not any(_QUOTED_HEADING.fullmatch(b) for b in baseline.blocks):
        return baseline
    parents = list(baseline.parents)
    for number, revisions in mapped.items():
        if len(revisions) != 1:
            continue
        rid, = revisions
        if rid not in required or rid not in index:
            continue
        slot = index[rid]
        title = _title(slot)
        suffix = f" [{number}]"
        endings = (suffix, suffix + " |")
        children = defaultdict(set)
        for i in set(slot.parents) - {0}:
            label = slot.blocks[i - 1]
            if _RULE.search(label) and not _SCOPE.search(_key(label)):
                continue
            if re.fullmatch(r"\*\*.+\*\*", label) and not list(prose_numbers(label)):
                children[(slot.parents[i - 1], label + suffix)].add(i)
        active = {0: 0}
        for pos, (block, outer) in enumerate(zip(baseline.blocks, baseline.parents, strict=True), 1):
            if not outer or baseline.blocks[outer - 1] != title or not block.endswith(endings):
                active = {0: 0}
                continue
            matches = [(parent, i) for parent in active for i in children.get((parent, block), ())]
            if (len(matches) != 1 and _QUOTED_HEADING.fullmatch(block)
                    and pos < len(parents) and baseline.blocks[pos].endswith(endings)):
                # Losing a rendered heading can silently turn a scoped rule
                # into an unconditional one. A deleted or ambiguous label
                # has no parent chain we can certify for the following body.
                return reject(pos, {number})
            if len(matches) == 1:
                parent, i = matches[0]
                active = {k: v for k, v in active.items() if v <= active[parent]}
                active[i] = pos
            elif len(active) > 1 and not matches:
                chain = [outer, *(v for v in active.values() if v), pos]
                for parent, child in pairwise(chain):
                    parents[child - 1] = parent
            else:
                active = {0: 0}
    return replace(baseline, parents=tuple(parents))


def _labels(slot, pos, *, baseline):
    parent = slot.parents[pos - 1]
    labels = []
    while parent:
        label = slot.blocks[parent - 1]
        labels.append(re.sub(r" \[\d+\]$", "", label) if baseline else label)
        parent = slot.parents[parent - 1]
    return labels


def _frame(slot, pos, *, baseline, numbers):
    """Do not use a grammatical paraphrase outside its whole local context.

    A sentence in a different heading or beside a changed exception may have
    the same predicate. Avoid guessing the meaning of every possible qualifier.
    Separate citations may establish another independent rule in the old draft.
    """
    labels = _labels(slot, pos, baseline=baseline)
    body = []
    for (header, key), refs in _facts(slot.blocks[pos - 1], True, baseline=baseline):
        if header:
            # Rows are already checked with all columns and unique labels.
            continue
        if (refs and numbers and refs.isdisjoint(numbers) and _RULE.search(key)
                and not _FOLLOWUP.search(key) and not _INTRO.search(key)):
            continue
        if (re.fullmatch(r"请(?:保留|保存|留存)[\w]{1,16}", key)
                and not _RULE.search(key) and not _SCOPE.search(key)):
            continue
        body.append(equivalence_key(((), (header, key))) or key)
    return labels, body


def _same_frame(frame, slot, pos, numbers):
    old_labels, old_body = frame
    labels, body = _frame(slot, pos, baseline=False, numbers=numbers)
    return old_body == body and (old_labels == labels or old_labels == [*labels, _title(slot)])


def _statements(block):
    if table := table_parts(block):
        header, rows = table
        for row in rows:
            yield header + "\n" + row
        return
    start = 0
    for match in _BOUNDARY.finditer(block):
        yield block[start:match.end()].strip()
        start = match.end()
    if start < len(block):
        yield block[start:].strip()


def _failed_statement(slot, pos, fact, numbers):
    """Display the original clause, never the normalized comparison key."""
    block = slot.blocks[pos - 1]
    if fact and "\n" not in fact[1][1]:
        # A paragraph may contain both verified and unverified statements.
        # Retain grouped exceptions and the column labels for a failed row.
        for part in _statements(block):
            if part and any(key == fact[1] and refs <= numbers for key, refs in _facts(part, True, baseline=True)):
                block = part
                break
    parents = reversed(_labels(slot, pos, baseline=False))
    return "\n".join([*parents, block])


def _excerpts(slot):
    for pos, block in enumerate(slot.blocks, 1):
        parents = reversed(_labels(slot, pos, baseline=False))
        scope = "".join(text + "\n" for text in parents)[:120]
        width = 320 - len(scope)
        for i in range(0, len(block), width - 80):
            yield scope + block[i:i + width]


def _rule_gap(baseline, pos, fact, numbers, mapped, required, index):
    """Excerpt only authorized mandatory revisions mapped to the failed citation."""
    rule = _failed_statement(baseline, pos, fact, numbers)
    positions = numbers or (mapped.keys() if len(mapped) == 1 else ())
    # Overlap ranks display snippets only, after the proof has failed.
    pairs = set(pairwise(rule[:800]))
    candidates = []
    for n in sorted((p for p in positions if re.fullmatch(r"[1-9][0-9]{0,4}", p)), key=int):
        for rid in required:
            if rid not in mapped.get(n, ()) or rid not in index:
                continue
            slot = index[rid]
            score, excerpt = max(((len(pairs.intersection(pairwise(s))), s) for s in _excerpts(slot)),
                                 default=(0, ""), key=lambda item: item[0])
            if excerpt:
                candidates.append((score, {"position": int(n), "name": slot.name[:160], "excerpt": excerpt}))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return {"rule": rule[:800], "sources": [source for _, source in candidates[:4]]}


def match_rules(baseline, required, index, revision_context, *, diagnostic=None):
    """Only an equivalent whole rule in the same authorized lineage may be restored."""
    mapped = defaultdict(set)
    if revision_context:
        for row in revision_context:
            mapped[str(row["position"])].add(row["revision_id"])
    else:
        for i, rid in enumerate(required, 1):
            mapped[str(i)].add(rid)

    def reject(pos, numbers, fact=None) -> None:
        if diagnostic is not None:
            diagnostic.update(_rule_gap(baseline, pos, fact, numbers, mapped, required, index))

    scoped = _rendered_scopes(baseline, required, index, mapped, reject)
    if scoped is None:
        return None
    baseline = scoped
    origin = set().union(*mapped.values())
    available = defaultdict(list)
    for rid in required:
        if rid not in index or rid not in origin:
            continue
        for fact, _, pos in _rules(index[rid], baseline=False):
            available[fact].append((rid, pos))

    # Build the alternate index only if a whole authorized fact is missing.
    # A repeated rule in a different revision cannot supply an omitted clause.
    equivalent = None
    retained = defaultdict(set)
    contract = None
    previous = None
    for fact, numbers, pos in _rules(baseline, baseline=True):
        if numbers and not numbers <= mapped.keys():
            return reject(pos, numbers, fact)
        allowed = set().union(*(mapped[n] for n in numbers)) if numbers else origin
        if len(numbers) > 1 and (fact[0] or "\n" in fact[1][1]):
            # Distinct citations on a rule and its attached exception must
            # agree on a complete passage. A union could borrow the exception.
            allowed = set.intersection(*(mapped[n] for n in numbers))
        found = [(rid, i) for rid, i in available.get(fact, ()) if rid in allowed]
        parent = baseline.parents[pos - 1]
        rendered = parent and _QUOTED_HEADING.fullmatch(baseline.blocks[parent - 1])
        if rendered and found:
            # A still-present subheading cannot protect a sentence that has
            # moved into another sibling, even when that sentence is unchanged.
            labels = _labels(baseline, pos, baseline=True)
            found = [(rid, i) for rid, i in found
                     if labels == [*_labels(index[rid], i, baseline=False), _title(index[rid])]]
        unambiguous = len(numbers) == 1 or (not numbers and len(mapped) == 1)
        if not found and unambiguous and (key := equivalence_key(fact)) is not None:
            if equivalent is None:
                equivalent = defaultdict(list)
                for candidate, positions in available.items():
                    if (proof := equivalence_key(candidate)) is not None:
                        equivalent[proof].extend(positions)
            candidates = [(rid, i) for rid, i in equivalent.get(key, ()) if rid in allowed]
            if candidates:
                frame = _frame(baseline, pos, baseline=True, numbers=numbers)
                found = [(rid, i) for rid, i in candidates
                         if _same_frame(frame, index[rid], i, numbers)]
        if rendered and not found:
            return reject(pos, numbers, fact)
        if not found and len(numbers) == 1 and allowed <= index.keys() and allowed <= set(required):
            from .association_alignment import match_passage, match_prerequisite

            number, = numbers
            slots = [index[rid] for rid in allowed]
            if len(slots) == 1 and (witness := match_prerequisite(fact, slots[0], baseline, pos, number)):
                found = [witness]
            elif witness := match_passage(fact, slots, baseline, pos, number):
                found = [witness]
                contract = found
        if not found and contract and not numbers and len(mapped) == 1:
            from .association_alignment import describes_contract

            if describes_contract(fact):
                found = contract
        if not found:
            return reject(pos, numbers, fact)
        # A paragraph break can separate the premise and its requirements.
        # Preserve that adjacency in one revision, even for literal hits.
        header, text = fact[1]
        if previous and not header:
            last, premise, hits = previous
            if (pos == last + 1 and attached_requirement(premise, text)
                    and (len(hits) != 1 or found != [(hits[0][0], hits[0][1] + 1)])):
                return reject(pos, numbers, fact)
        previous = None if header else (pos, text.rsplit("\n", 1)[-1], found)
        for rid, i in found:
            retained[rid].add(i)
    return dict(retained)


def has_rules(text):
    """Check the local baseline even for a still-valid explicit refresh."""
    from .association_grounding import SourceSlot

    prior = SourceSlot.read({"revision_id": "", "name": "", "content": text})
    return next(_rules(prior, baseline=True), None) is not None
