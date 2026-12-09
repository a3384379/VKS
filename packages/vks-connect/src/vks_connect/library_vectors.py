"""Read and rank only the vectors already present in a saved library."""

import math
import sys
from array import array
from base64 import b64decode
from dataclasses import dataclass
from functools import cached_property

MAX_DIMENSIONS = 8192
MAX_CHUNKS = 60000
MAX_MATRIX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class LibraryVectors:
    model: str
    dimensions: int
    chunks: list

    @classmethod
    def read(cls, rag, sections, *, checkpoint=lambda: None):
        if not isinstance(rag, dict) or rag.get("encoding") != "float32-le-base64":
            return None
        model, dimensions, chunks = (rag.get(key) for key in ("model", "dimensions", "chunks"))
        if (
            not isinstance(model, str)
            or not model.strip()
            or len(model) > 200
            or type(dimensions) is not int
            or not 1 <= dimensions <= MAX_DIMENSIONS
            or not isinstance(chunks, list)
            or len(chunks) > MAX_CHUNKS
        ):
            return None
        parsed = []
        for index, chunk in enumerate(chunks):
            if index % 128 == 0:
                checkpoint()
            if not isinstance(chunk, dict):
                continue
            section_id, vector = chunk.get("section_id"), chunk.get("vector")
            if not isinstance(section_id, str) or section_id not in sections or not isinstance(vector, str):
                continue
            if len(vector) != 4 * ((4 * dimensions + 2) // 3):
                continue
            try:
                raw = b64decode(vector, validate=True)
            except ValueError:
                continue
            if len(raw) != 4 * dimensions:
                continue
            values = array("f")
            values.frombytes(raw)
            if sys.byteorder != "little":
                values.byteswap()
            norm = math.sqrt(math.sumprod(values, values))
            if math.isfinite(norm) and norm > 0:
                parsed.append((section_id, values, 1 / norm))
        return cls(model, dimensions, parsed) if parsed else None

    def info(self):
        return {"model": self.model, "dimensions": self.dimensions, "indexed_chunks": len(self.chunks)}

    def rank(self, vector, limit, *, eligible=None):
        norm = math.sqrt(math.sumprod(vector, vector))
        if not norm or not math.isfinite(norm):
            return []
        ranked = {}
        for section_id, values, inverse_norm in self.chunks:
            if eligible is not None and section_id not in eligible:
                continue
            score = math.sumprod(vector, values) * inverse_norm / norm
            if score > ranked.get(section_id, 0):
                ranked[section_id] = score
        return sorted(ranked, key=lambda sid: (-ranked[sid], sid))[:limit]

    @cached_property
    def _matrix(self):
        if not self.chunks or len(self.chunks) * self.dimensions * 4 > MAX_MATRIX_BYTES:
            return None
        try:
            import numpy as np

            ids = sorted({sid for sid, _, _ in self.chunks})
            indices = {sid: i for i, sid in enumerate(ids)}
            owners = np.array([indices[sid] for sid, _, _ in self.chunks], dtype=np.int32)
            values = np.array([vector for _, vector, _ in self.chunks], dtype=np.float32)
            inverse_norms = np.asarray([inv for _, _, inv in self.chunks], dtype=np.float64)
            np.multiply(values, inverse_norms[:, None], out=values)
            groups = {sid: [] for sid in ids}
            for sid, vector, inv in self.chunks:
                groups[sid].append((vector, inv))
            return np, ids, owners, values, groups
        except (ImportError, MemoryError, ValueError):
            return None

    def rank_many(self, vectors, limit, *, eligible=None):
        if not vectors or self._matrix is None:
            return [self.rank(vector, limit, eligible=eligible) for vector in vectors]
        np, ids, owners, matrix, groups = self._matrix
        allowed = np.array([eligible is None or sid in eligible for sid in ids])
        cutoff = min(int(allowed.sum()), max(80, 2 * limit))
        if not cutoff:
            return [[] for _ in vectors]
        norms = [math.sqrt(math.sumprod(vector, vector)) for vector in vectors]
        valid = [norm > 0 and math.isfinite(norm) for norm in norms]
        unit_vectors = np.zeros((len(vectors), self.dimensions), dtype=np.float32)
        for i, (vector, norm) in enumerate(zip(vectors, norms, strict=True)):
            if valid[i]:
                np.divide(np.asarray(vector, dtype=np.float64), norm, out=unit_vectors[i])
        shortlist_scores = matrix @ unit_vectors.T
        results = []
        # Include near-ties in the shortlist and rerank them with the original scalar score.
        tolerance = 2 * self.dimensions * np.finfo(np.float32).eps
        for i, (vector, norm, column) in enumerate(zip(vectors, norms, shortlist_scores.T, strict=True)):
            if not valid[i]:
                results.append([])
                continue
            scores = np.full(len(ids), -np.inf, dtype=np.float32)
            np.maximum.at(scores, owners, column)
            scores[~allowed] = -np.inf
            floor = np.partition(scores, -cutoff)[-cutoff] - tolerance
            candidates = (ids[i] for i in np.flatnonzero(allowed & (scores >= floor)))
            ranked = {sid: max(math.sumprod(vector, v) * inv / norm for v, inv in groups[sid]) for sid in candidates}
            results.append(sorted((sid for sid, score in ranked.items() if score > 0),
                                  key=lambda sid: (-ranked[sid], sid))[:limit])
        return results
