"""Constrain a second maintenance attempt to new, directly relevant evidence."""

import re

from .association_grounding import SourceSlot, table_parts
from .association_text import visible_evidence
from .service import sha

# Fixed machine signals in the existing unknowns array. A provider that
# doesn't emit them still follows the original abstention/threshold gates.
REFUSALS = {
    "SCOPE_MISMATCH": "必需来源不适用于当前入口，已保留原关联",
    "SOURCE_CONFLICT": "必需来源存在冲突，已保留原关联",
    "MISSING_EVIDENCE": "当前依据不足，已保留原关联",
    "LOW_CONFIDENCE": "模型置信度不足，已保留原关联",
    "NO_DIRECT_ANSWER": "模型未返回可核对的章节引用",
}


def refusal(answer):
    unknowns = answer["unknowns"]
    if unknowns and unknowns[0] in REFUSALS:
        return unknowns[0]
    if not answer["section_revision_ids"]:
        return "NO_DIRECT_ANSWER"
    if answer["confidence"] < 0.7:
        return "LOW_CONFIDENCE"
    return None


def template_subjects(direct):
    """Only the current template and its explicit entry facts, never parent captions."""
    captions = []
    for row in direct:
        text = row["content"]
        match = re.search(r"(?m)^该页面的静态界面文字按模板顺序为“([^\n]+)”。$", text)
        if match:
            captions.extend(match[1].split("”“"))
    # Limit distinct lookups even for templates with dozens of labels.
    result = {}
    for label in captions:
        label = re.sub(r"^(请输入|请选择|请填写)", "", label.strip(" ：:"))
        if 4 <= len(label) <= 48 and label not in {
            "暂无数据",
            "暂无记录",
            "开始时间",
            "结束时间",
            "开始日期",
            "结束日期",
            "操作成功",
            "操作失败",
            "确认提交",
            "确认取消",
            "确认删除",
            "立即提交",
            "返回列表",
            "查看详情",
            "重置条件",
        }:
            result[label] = None
        if len(result) == 4:
            break
    return list(result)


def _passages(row):
    for block in SourceSlot.read(row).blocks:
        # The table header is common to all rows, not an incremental fact.
        table = table_parts(block)
        if table:
            block = "\n".join(table[1])
        # Search words may ignore punctuation. Identity must keep operators,
        # units, decimal places and signs, and match the whole passage.
        value = re.sub(r"\s+", "", visible_evidence(block))
        if value:
            yield value


def expansion(rows, previous, pinned, label, direct, *, authorized):
    """Retain required chapters and allow at most two whole new business chapters."""
    required = [row for row in rows if row["revision_id"] in pinned]
    previous = set(previous)
    terms = [re.sub(r"[\W_]+", "", t).casefold() for t in [label, *template_subjects(direct)]]
    terms = {term for term in terms if len(term) >= 4 and not term.isdigit()}
    if not terms:
        return required
    # The expanded ranking may have displaced an earlier optional source.
    # Resolve hashes against the current authorized corpus, not just this shortlist.
    seen = {body for row in authorized if sha(row["revision_id"]) in previous for body in _passages(row)}

    def supports_target(body):
        if body in seen:
            return False
        words = re.sub(r"[\W_]+", "", body).casefold()
        return any(len(words) >= len(term) + 4 and term in words for term in terms)

    new = []
    for row in rows:
        rid = row["revision_id"]
        if rid in pinned or sha(rid) in previous or "· 原型核对 " in row["name"]:
            continue
        passages = list(_passages(row))
        # A new ID, header, URL, code sample or rewrapped passage alone is
        # insufficient. Match a target phrase in a substantive new passage.
        if any(supports_target(body) for body in passages):
            new.append(row)
            seen.update(passages)
            if len(new) == 2:
                break
    return [*required, *new]
