"""Share immutable term frequencies, never a target's permitted chapters or rank."""

import threading
import weakref
from array import array
from collections import OrderedDict
from sys import getsizeof


class PostingPool:
    def __init__(self, budget=64 * 1024 * 1024):
        self.budget = budget
        self.size = 0
        self.parts = OrderedDict()
        self.guard = threading.Lock()
        self.builders = weakref.WeakValueDictionary()

    def get(self, key, build, check):
        with self.guard:
            if key in self.parts:
                self.parts.move_to_end(key)
                return self.parts[key][0]
            lock = self.builders.setdefault(key, threading.Lock())
        while not lock.acquire(timeout=0.1):
            if check:
                check()
        try:
            with self.guard:
                if key in self.parts:
                    return self.parts[key][0]
            data = build()
            postings, lengths = data
            cost = (getsizeof(postings) + sum(getsizeof(term) + getsizeof(values) for term, values in postings.items())
                    + getsizeof(lengths) + 32 * len(lengths) + getsizeof(key)
                    + sum(getsizeof(row) + sum(map(getsizeof, row)) for row in key))
            if cost <= self.budget:
                with self.guard:
                    self.size += cost
                    self.parts[key] = data, cost
                    while self.size > self.budget:
                        _, (_, evicted) = self.parts.popitem(last=False)
                        self.size -= evicted
            return data
        finally:
            lock.release()


class MappedPostings:
    def __init__(self, pool, rows, term_counts, check):
        # An added proof changes only its bucket. Map local positions back
        # to the exact authorized order before computing IDF and scores.
        buckets = {}
        for index, row in enumerate(rows):
            buckets.setdefault(hash(row["revision_id"]) % 32, []).append(index)
        self.parts = []
        self.lengths = [0] * len(rows)
        for positions in buckets.values():
            if check:
                check()
            group = [rows[i] for i in positions]
            key = tuple((r["revision_id"], r["document_name"], r["name"], r["content"]) for r in group)

            def build(group=group):
                postings, lengths = {}, []
                for i, terms in enumerate(term_counts(group, check)):
                    lengths.append(sum(terms.values()))
                    for term, count in terms.items():
                        if term not in postings:
                            postings[term] = array("I")
                        postings[term].extend((i, count))
                return postings, lengths

            postings, lengths = pool.get(key, build, check)
            self.parts.append((positions, postings))
            for i, length in zip(positions, lengths, strict=True):
                self.lengths[i] = length

    def get(self, term, default=()):
        entries = []
        for positions, postings in self.parts:
            local = postings.get(term, ())
            entries.extend((positions[local[i]], local[i+1]) for i in range(0, len(local), 2))
        if not entries:
            return default
        entries.sort()
        return array("I", (v for entry in entries for v in entry))
