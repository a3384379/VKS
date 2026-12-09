"""Bounded, demand-built keyword postings for the existing scorer."""

from array import array
from collections import OrderedDict
from threading import Lock

# At most 128 postings of 60,000 four-byte section positions.
MAX_TERMS = 128
MAX_RANKINGS = 32


class LexicalCandidates:
    def __init__(self, sections):
        self.ids = tuple(sections)
        self.postings = OrderedDict()
        self.rankings = OrderedDict()
        self.lock = Lock()

    def select(self, sections, query, query_terms, eligible, checkpoint):
        with self.lock:
            missing = query_terms.difference(self.postings)
            found = {term: array("I") for term in missing}
            if found:
                for position, sid in enumerate(self.ids):
                    if position % 256 == 0:
                        checkpoint()
                    counts = sections[sid].counts
                    for term, positions in found.items():
                        if term in counts:
                            positions.append(position)
            term_positions = set()
            for term in query_terms:
                posting = self.postings.get(term)
                if posting is None:
                    self.postings[term] = posting = found[term]
                self.postings.move_to_end(term)
                term_positions.update(posting)
            while len(self.postings) > MAX_TERMS:
                self.postings.popitem(last=False)
        for position, sid in enumerate(self.ids):
            if position % 256 == 0:
                checkpoint()
            if eligible is not None and sid not in eligible:
                continue
            section = sections[sid]
            # Native full-string checks preserve bonuses for ASCII fragments,
            # single characters and exact phrases anywhere in the chapter.
            if position in term_positions or query in section.indexed_title or query in section.indexed_text:
                yield sid

    def cached_ranking(self, key):
        with self.lock:
            ranking = self.rankings.get(key)
            if ranking is not None:
                self.rankings.move_to_end(key)
            return ranking

    def remember_ranking(self, key, ranking):
        with self.lock:
            self.rankings[key] = ranking
            self.rankings.move_to_end(key)
            if len(self.rankings) > MAX_RANKINGS:
                self.rankings.popitem(last=False)
