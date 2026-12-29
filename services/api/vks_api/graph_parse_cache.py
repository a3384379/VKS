"""Bounded, process-local memoization of immutable graph syntax only."""

from collections import OrderedDict
from threading import Lock


class ParseCache:
    """Keys are exact inputs. Each parser defines its own weight unit."""

    def __init__(self, entries, budget):
        self._entries = entries
        self._budget = budget
        self._records = OrderedDict()
        self._size = 0
        self._lock = Lock()

    def get(self, key):
        with self._lock:
            item = self._records.get(key)
            if item is not None:
                self._records.move_to_end(key)
                return item[0]

    def remember(self, key, record, weight):
        if record is None or weight > self._budget:
            return record
        # Parsing happens outside the lock. Two concurrent misses must
        # charge the budget only once and never expose a partial result.
        with self._lock:
            if key in self._records:
                self._records.move_to_end(key)
                return self._records[key][0]
            while len(self._records) >= self._entries or self._size + weight > self._budget:
                _, (_, removed) = self._records.popitem(last=False)
                self._size -= removed
            self._records[key] = record, weight
            self._size += weight
        return record
