"""Versioned graph proof sets. A joint proof requires every member to be visible."""

import re
import unicodedata
from collections import defaultdict


def substantive_quote(quote, question):
    """Compatibility entry point for existing proof consumers."""
    from .graph_gap_rules import substantive_quote as check_quote

    return check_quote(quote, question)


def proof_keys(value):
    return (value,) if isinstance(value, str) else tuple(value or ())


def proof_map(record):
    return record.get("auto_resolved_gaps", {}) | record.get("gap_proof_sets", {})


def compact(keys):
    ordered = sorted(set(keys))
    return ordered[0] if len(ordered) == 1 else ordered


def visible_proof(value, evidence):
    keys = proof_keys(value)
    return bool(keys) and all(key in evidence for key in keys)


def contradictory(claims):
    """Compare explicit opposing rules in the same textual scope, never across conditions."""
    from .graph_source_text import statements

    rules = {}
    for claim in claims:
        text = unicodedata.normalize("NFKC", claim).casefold()
        for sentence in statements(text.replace("\n", "。")):
            line = re.sub(r"\s+|\[\d+\]", "", sentence).strip("|*")
            # Include the subject, conditions and action in the identity.
            match = re.fullmatch(r"(.*?)(不允许|禁止|不得|允许)(.+)", line)
            if match:
                subject, modal, action = match.groups()
                key = ("permission", subject, action)
                value = modal == "允许"
            else:
                match = re.fullmatch(r"(.+?(?:上限|最多|至多|至少|不超过|限额|最大值))(?:为|是|:)?(\d+(?:\.\d+)?)(.+)", line)
                if not match:
                    continue
                subject, number, suffix = match.groups()
                key = ("limit", subject, suffix)
                value = number.rstrip("0").rstrip(".") if "." in number else number
            if rules.setdefault(key, value) != value:
                return True
    return False


def group_matches(groups, matching, evidence_for):
    by_gap = defaultdict(set)
    for group in groups:
        if gaps := matching[group.id]:
            key = evidence_for(group).key
            for gap in gaps:
                by_gap[gap].add(key)
    return {gap: compact(keys) for gap, keys in by_gap.items()}


def _gap_passage(line):
    from .graph_source_text import metadata

    if metadata(line):
        return False
    # A copied checklist item is not an observation, even in a targeted supplement.
    text = re.sub(r"^(?:[-*+]|[0-9]+[.)、])?\s*(?:\[[ xX]\]\s*)?", "", line.strip(" |*"))
    # A pending-gap note and a description of missing evidence can both
    # contain the full vocabulary of a question without answering it.
    text = re.sub(r"^\[K[0-9]+\]\s*", "", text)
    if text.startswith("已有补充资料可供排查，仍需验证该缺口"):
        return False
    if re.match(r"^资料仅说明.+[，,。]\s*(?:但)?未(?:列|提供|说明|给出)", text):
        return False
    if not text or text.endswith(("?", "？")) or re.fullmatch(r"[:| -]+", text):
        return False
    if text.startswith("#") or re.match(r"^(?:待核对|待确认|待验证|需要补充|需提供|尚未取得|尚无证据)", text):
        return False
    if re.search(r"尚未(?:逐项)?(?:确认|核实|验证|取得)|仍(?:缺|待核|需补)|暂无证据|有待核实", text):
        return False
    return not re.match(r"^(?:待补|需补充|请补|补(?:同一|目标|本项目|实际)|尚缺|缺少证据|待核实[：:])", text)


def answers_supported(claims):
    return (all(any(_gap_passage(line) for line in claim.splitlines()) for claim in claims)
            and not contradictory(claims))


def combine(retained, added, evidence):
    result = dict(retained)
    for gap, value in added.items():
        # A previous request for evidence is not a prerequisite of a new answer.
        prior = proof_keys(retained.get(gap))
        keys = [k for k in prior if any(_gap_passage(line) for line in evidence[k].claim.splitlines())]
        result[gap] = compact([*keys, *proof_keys(value)])
    return result


def placeholder(line):
    text = line.strip().lstrip("> ").strip()
    text = re.sub(r"^(?:[-*+]|\d+[.)、])(?:\s+|$)", "", text).strip()
    return not text or text in {"[ ]", "[]"} or bool(re.fullmatch(r"<[^<>]+>", text))
