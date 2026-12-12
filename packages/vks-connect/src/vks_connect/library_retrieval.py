"""Bounded local decomposition and merging for offline library questions."""

import re
from collections import Counter, defaultdict, deque

from .library_search_text import CJK_TERMS, normalized

CLAUSES = re.compile(
    r"[，,。；;！？?!\n]+|如果|假如|也就是|以及|或者|然后|同时|另外|\b(?:and|or|also)\s+(?=how|what|whether)"
    r"|(?=(?:怎么|如何|能不能|能否|是否)(?=[\u3400-\u9fff]))", re.IGNORECASE,
)
INTRO = re.compile(
    r"^(?:我想知道|请问|帮我查一下|帮我分析下|我想问一下|这笔|现在|客户申请|用户申请|"
    r"其他系统|然后|这边|需要|要(?=增加|新增|接入|修改|变更)|接入|增加|新增|怎么|如何|能不能|能否|是否)+"
)
GENERIC = re.compile(r"^(?:需要|会有|会|要)?(?:哪些变动|哪些地方受影响|哪些地方会受影响|什么影响|影响范围|怎么处理|怎么办)$")
SEPARATORS = re.compile(r"这边|涉及|要增加|需要新增|过程中|之后|以后|的时候|应该|还是|如何|怎么|或者|还能|以及|(?<=\w)和(?=\w)")
GENERIC_WORDS = {"需要", "哪些", "地方", "影响", "什么", "问题", "系统", "处理", "现在", "最后", "已经", "显示"}
CONTEXTUAL = re.compile(r"^(?:查|看|已|未|重新|再次|重复|撤回|删除|编辑|同步|交互|取消|重试|退回|回滚|变更)")
MAX_FACETS = 4
CANDIDATE_LIMIT = 20


def _title_phrases(library, fragments, eligible):
    """Select specific phrases actually present in headings of the selected library."""
    candidates = set()
    for fragment in fragments:
        for text in CJK_TERMS.findall(fragment):
            for start in range(len(text) - 1):
                candidates.update(text[start:end] for end in range(start + 2, min(len(text), start + 9) + 1))
    if eligible is None and hasattr(library, "heading_counts"):
        return library.heading_counts(candidates - GENERIC_WORDS)
    starts = defaultdict(list)
    for phrase in sorted(candidates - GENERIC_WORDS, key=lambda value: (-len(value), value)):
        starts[phrase[:2]].append(phrase)
    counts = Counter()
    headings = {normalized(section.title) for sid, section in library.sections.items()
                if eligible is None or sid in eligible}
    for heading in headings:
        found = set()
        for i in range(len(heading) - 1):
            found.update(phrase for phrase in starts.get(heading[i:i + 2], ()) if heading.startswith(phrase, i))
        counts.update(found)
    return counts


def _heading_terms(part, phrases):
    words = []
    position = 0
    while position < len(part):
        options = (part[position:end] for end in range(position + 2, min(position + 9, len(part)) + 1))
        phrase = max((item for item in options if item in phrases), key=len, default="")
        if phrase:
            words.append(phrase)
        position += len(phrase) or 1
    return words


def query_plan(question, *, library=None, eligible=None, subqueries=()):
    question = question.strip()
    if subqueries:
        return tuple(dict.fromkeys(query.strip() for query in subqueries if query.strip())) or (question,)
    if len(question) < 18:
        return (question,)
    fragments = []
    text = re.sub(r"没有及时响应|未及时响应|一直没返回", "超时", question)
    text = re.sub(r"避免两次|避免再次|又出一遍", "重复", text)
    text = re.sub(r"改了|更改了", "变更", text)
    for part in CLAUSES.split(text):
        part = re.sub(r"(?:这边|以后|过程中|等)$", "", INTRO.sub("", part.strip())).strip()
        if len(part) < 2 or GENERIC.fullmatch(part):
            continue
        if fragments and len(part) <= 5 and part.startswith(("有", "且", "并", "还")):
            fragments[-1] = f"{fragments[-1]} {part}"
        elif part not in fragments:
            fragments.append(part)
    if len(fragments) < 2:
        return (question,)
    if library is not None:
        phrases = _title_phrases(library, fragments, eligible)
        narrowed = []
        anchor = ""
        for fragment in fragments:
            words = []
            for part in SEPARATORS.split(fragment):
                words.extend(_heading_terms(part, phrases) if len(part) > 6 else (part.strip(),))
            if not words:
                words = [fragment]
            terms = " ".join(dict.fromkeys(word for word in words if word and word not in GENERIC_WORDS))
            if not terms:
                continue
            if not anchor:
                anchor = max((phrase for phrase in phrases if phrase in terms),
                             key=lambda value: (len(value), phrases[value], value), default="")
            elif anchor and CONTEXTUAL.match(terms) and anchor not in terms:
                terms = f"{anchor} {terms}"
            narrowed.append(terms)
        fragments = list(dict.fromkeys(narrowed)) or fragments
    if len(fragments) > MAX_FACETS:
        fragments = [fragments[i * (len(fragments) - 1) // (MAX_FACETS - 1)] for i in range(MAX_FACETS)]
    return tuple(dict.fromkeys([*fragments, question]))


def planned_search(library, queries, limit, *, vectors=(), index=None, eligible=None, primary=None,
                   checkpoint=lambda: None):
    pool = limit if len(queries) == 1 else max(limit, CANDIDATE_LIMIT)
    checkpoint()
    semantic = index.rank_many(vectors, max(30, pool * 2), eligible=eligible) if vectors and index else [()] * len(queries)
    streams = deque()
    results = {}
    for query, ranked in zip(queries, semantic, strict=True):
        checkpoint()
        candidates = library.search_candidates(
            query, pool, semantic=ranked, eligible=eligible, checkpoint=checkpoint,
        )
        if query == primary and len(queries) > 1:
            # Preserve the strongest direct hits before allocating room to the facets.
            for sid, match in candidates[:limit // 3]:
                results[sid] = library.search_result(sid, query, match)
        streams.append((query, iter(candidates)))
    # Reserve room for each aspect while merging identical revision IDs.
    while streams and len(results) < limit:
        query, stream = streams.popleft()
        for sid, match in stream:
            if sid in results:
                continue
            checkpoint()
            results[sid] = library.search_result(sid, query, match)
            streams.append((query, stream))
            break
    return list(results.values())


def local_search(library, question, limit=8, *, eligible=None, retrieval_mode="auto", checkpoint=lambda: None):
    queries = query_plan(question, library=library, eligible=eligible) if retrieval_mode == "auto" else (question,)
    index = library.local_vectors if retrieval_mode == "auto" else None
    vectors = []
    if index:
        from .local_embeddings import LocalModelError, local_query

        try:
            for query in queries:
                checkpoint()
                vectors.append(local_query(query))
        except LocalModelError:
            vectors = []
    return planned_search(library, queries, limit, vectors=vectors, index=index, eligible=eligible,
                          primary=question.strip(), checkpoint=checkpoint)
