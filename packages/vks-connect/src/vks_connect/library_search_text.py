"""Normalization, scoring and excerpts shared by both keyword readers."""

import math
import re
import unicodedata
from collections import defaultdict

ASCII_TERMS = re.compile(r"[a-z0-9_]+")
CJK_TERMS = re.compile(r"[\u3400-\u9fff]+")
MARKDOWN_MARKER = re.compile(r"#{1,6}\s|`{3,}|~{3,}")


def normalized(value):
    return unicodedata.normalize("NFKC", value).casefold()


def terms(value):
    yield from ASCII_TERMS.findall(value)
    for run in CJK_TERMS.findall(value):
        if len(run) == 1:
            yield run
        else:
            yield from (run[i : i + 2] for i in range(len(run) - 1))


def keyword_score(postings, text_length, exact_title, exact_text):
    weight = 1 + text_length / 2400
    score = sum((1 + math.log(count)) / weight + (4 if in_title else 0) for count, in_title in postings)
    if exact_title:
        score += 20
    if exact_text:
        score += 4
    return score


def quote_start(content, query_terms):
    best_score = (-1, False)
    perfect = (len(query_terms), True)
    start = offset = 0
    for raw in content.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        stripped = line.lstrip()
        if stripped and not MARKDOWN_MARKER.match(stripped):
            for left in range(0, len(line), 360):
                part = line[left:left + 480]
                score = (len(query_terms.intersection(terms(normalized(part)))), len(part) >= 24)
                if score > best_score:
                    best_score, start = score, offset + left
                if score == perfect or left + 480 >= len(line):
                    break
        if best_score == perfect:
            break
        offset += len(raw)
    return start


def fuse_candidates(lexical, semantic, limit):
    ranking = lexical
    if semantic:
        fusion = defaultdict(float)
        for matches in (lexical, semantic):
            for rank, sid in enumerate(matches, 1):
                fusion[sid] += 1 / (60 + rank)
        ranking = sorted(fusion, key=lambda sid: (-fusion[sid], sid))
    return [(sid, "hybrid" if sid in semantic and sid in lexical else "semantic" if sid in semantic else "keyword")
            for sid in ranking[:limit]]
