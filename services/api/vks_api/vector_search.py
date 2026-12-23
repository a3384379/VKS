"""Permission-scoped native shortlist with exact original scoring and ties."""

import json
import math
import threading
from array import array
from collections import OrderedDict
from weakref import WeakValueDictionary


def decode(blob):
    result = array("f")
    result.frombytes(blob)
    return result


class ExactVectorSearch:
    def __init__(self, max_bytes=128 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.builds = WeakValueDictionary()
        self.bytes = 0

    def snapshot(self, store, pid, space, revisions, dimensions, *, expected=None, content_hashes=None, check=None):
        # Revisions come from THIS request's authorized corpus, never a cached
        # permission decision. The DB epoch detects rebuilds in other processes.
        scope = tuple(sorted(revisions))
        snapshots = store.batch_reads()
        chunk_scope = None if expected is None else tuple(sorted(expected))
        shared = content_hashes is not None
        snapshot_key = ("matrix", pid, space, scope, dimensions, chunk_scope, shared)
        if snapshot_key in snapshots:
            return snapshots[snapshot_key]
        while True:
            with store.db() as db:
                db.execute("BEGIN")
                epoch = db.execute(
                    "SELECT value FROM chunk_scope_epoch WHERE project=? AND space=?", (pid, space),
                ).fetchone()
                key = (*snapshot_key, epoch[0] if epoch else 0)
                with self.lock:
                    cached = self.cache.get(key)
                    if cached is not None:
                        self.cache.move_to_end(key)
                        snapshots[snapshot_key] = cached[0]
                        return cached[0]
                    build = self.builds.get(key)
                    if build is None:
                        build = threading.Lock()
                        self.builds[key] = build
                    building = build.acquire(blocking=False)
                if building:
                    try:
                        found, size = self._read_matrix(
                            db, store, pid, space, scope, dimensions, expected, content_hashes, check,
                        )
                        self._remember(key, found, size)
                        snapshots[snapshot_key] = found
                        return found
                    finally:
                        build.release()
            # Drop the read transaction before waiting and re-read the epoch
            # after the builder finishes, in case another process wrote to it.
            while not build.acquire(timeout=0.1):
                if check:
                    check()
            build.release()
            if check:
                check()

    def _read_matrix(self, db, store, pid, space, scope, dimensions, expected, content_hashes, check):
        shared = content_hashes is not None
        rows = db.execute(
            "SELECT id,revision,start,content,embedding FROM chunks WHERE project=? AND space=? "
            "AND revision IN (SELECT value FROM json_each(?))",
            (pid, space, json.dumps(scope)),
        ).fetchall()
        rejected = False
        if expected is not None:
            verified = {}
            for row in rows:
                if check:
                    check()
                cid, revision, start, content, blob = row
                if (
                    expected.get(cid) == (revision, start, content)
                    and isinstance(blob, bytes)
                    and len(blob) == dimensions * 4
                    and 0.999 <= math.hypot(*decode(blob)) <= 1.001
                ):
                    verified[cid] = row
                else:
                    rejected = True
            if shared:
                missing = expected.keys() - verified.keys()
                blobs = store.content_vectors(db, pid, space, {content_hashes[cid] for cid in missing})
                for cid in missing:
                    if check:
                        check()
                    blob = blobs.get(content_hashes[cid])
                    if blob is None:
                        continue
                    if (
                        not isinstance(blob, bytes)
                        or len(blob) != dimensions * 4
                        or not 0.999 <= math.hypot(*decode(blob)) <= 1.001
                    ):
                        rejected = True
                        continue
                    verified[cid] = (cid, *expected[cid], blob)
            rows = [verified[cid] for cid in sorted(verified)]
        import numpy as np

        matrix = np.zeros((len(rows), dimensions), dtype=np.float64)
        valid = np.zeros(len(rows), dtype=bool)
        for i, row in enumerate(rows):
            blob = row[4]
            if isinstance(blob, bytes) and len(blob) == dimensions * 4:
                matrix[i] = decode(blob)
                valid[i] = True
        # Nonstandard vectors must still use the old dot-product semantics;
        # never discard a legacy vector merely because its norm is unusual.
        normal = valid & np.isfinite(matrix).all(axis=1) & (np.linalg.norm(matrix, axis=1) <= 1.001)
        cached = (rows, matrix, valid, normal, rejected)
        size = matrix.nbytes + sum(len(r[4]) if isinstance(r[4], bytes) else 0 for r in rows)
        return cached, size

    def _remember(self, key, snapshot, size):
        # Empty results are only retained for the current read batch.
        if 0 < size <= self.max_bytes:
            with self.lock:
                while self.cache and self.bytes + size > self.max_bytes:
                    _key, (_snapshot, previous_size) = self.cache.popitem(last=False)
                    self.bytes -= previous_size
                self.cache[key] = (snapshot, size)
                self.bytes += size

    def nearest(self, store, pid, space, revisions, query, limit=36, *, snapshot=None):
        cached = snapshot if snapshot is not None else self.snapshot(store, pid, space, revisions, len(query))
        rows, matrix, valid, normal, _ = cached
        if not rows:
            return []
        import numpy as np

        with np.errstate(invalid="ignore", over="ignore"):
            # einsum is a native C loop without a BLAS thread pool per request.
            scores = np.einsum("ij,j->i", matrix, np.asarray(query, dtype=np.float64), optimize=False)
        normal = normal & (math.isfinite(math.hypot(*query)) and math.hypot(*query) <= 1.001)
        uncertain = ~normal | (scores >= 1.001 - 1e-10) | (scores <= -1.001 + 1e-10)
        scores[uncertain] = -2.0
        # Native summation can differ from sumprod at the last bits. Enlarge the
        # shortlist by a conservative roundoff margin, then recompute ALL close
        # ties and unusual rows with the exact original sumprod implementation.
        threshold = np.partition(scores, max(0, len(rows) - limit))[max(0, len(rows) - limit)]
        indices = np.flatnonzero((scores >= threshold - 1e-10) | uncertain)

        def exact(i):
            if not valid[i]:
                return -2.0
            try:
                score = math.sumprod(decode(rows[i][4]), query)
            except (ValueError, OverflowError):
                return -2.0
            return score if math.isfinite(score) and -1.001 <= score <= 1.001 else -2.0

        result = [(int(i), exact(i)) for i in indices]
        result.sort(key=lambda item: (-item[1], item[0]))
        return [(*rows[i][:4], score) for i, score in result[:limit]]
