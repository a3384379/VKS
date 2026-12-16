"""Versioned graph proof sets. A joint proof requires every member to be visible."""

import re
import unicodedata
from collections import defaultdict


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
    rules = {}
    for claim in claims:
        text = unicodedata.normalize("NFKC", claim).casefold()
        for sentence in re.split(r"[。；;！!\n]", text):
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


def answers_supported(claims):
    from .graph_auto_evolution import _gap_passage

    return (all(any(_gap_passage(line) for line in claim.splitlines()) for claim in claims)
            and not contradictory(claims))


def combine(retained, added, evidence):
    from .graph_auto_evolution import _gap_passage

    result = dict(retained)
    for gap, value in added.items():
        # A previous request for evidence is not a prerequisite of a new answer.
        prior = proof_keys(retained.get(gap))
        keys = [k for k in prior if any(_gap_passage(line) for line in evidence[k].claim.splitlines())]
        result[gap] = compact([*keys, *proof_keys(value)])
    return result
