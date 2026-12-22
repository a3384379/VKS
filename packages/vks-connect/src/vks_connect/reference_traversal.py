"""Bounded reference traversal shared by the API and offline connector."""

from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import islice
from typing import Any

type Node = tuple[str, str | None]
MAX_DEPTH = 3
MAX_OCCURRENCES = 2048
MAX_VISITS = 256
MAX_NEW_TARGETS = 6
MAX_PATHS = 6


def direct_reference_path(seed_section_revision_id, reference_id, document_revision_id, section_revision_id):
    return {
        "seed_section_revision_id": seed_section_revision_id,
        "reference_id": reference_id,
        "target_kind": "section" if section_revision_id else "document",
        "target_document_revision_id": document_revision_id,
        "target_section_revision_id": section_revision_id,
        "depth": 1,
    }


def evidence_attribution(hit):
    path, others = hit.get("traversal"), hit.get("traversal_paths") or []
    paths = [path, *others] if path else others
    return {
        "reference_ids": list(dict.fromkeys(step["reference_id"] for route in paths for step in route["steps"])),
        **({"traversal": path} if path else {}),
        **({"traversal_paths": others} if others else {}),
        **({"outside_view": True} if hit.get("outside_view") else {}),
    }


@dataclass(frozen=True)
class Edge:
    target: Node
    step: dict[str, Any]
    leaf: bool = False
    source_range: dict[str, Any] | None = None


@dataclass(frozen=True)
class Path:
    root: Node
    edges: tuple[Edge, ...]

    def dto(self):
        return {
            "root_section_revision_id": self.root[1],
            "depth": len(self.edges),
            "steps": [edge.step for edge in self.edges],
        }


@dataclass
class TraversalResult:
    added: list[Node]
    paths: dict[Node, list[Path]]
    reached_depth: int
    stop_reasons: list[str]


def _layer_rows(frontier, outgoing):
    by_root = {}
    for path in frontier:
        node = path.edges[-1].target if path.edges else path.root
        by_root.setdefault(path.root, deque()).append((path, iter(outgoing(node))))
    roots = deque(by_root.values())
    while roots:
        sources = roots.popleft()
        path, items = sources.popleft()
        row = next(items, None)
        if row is not None:
            sources.append((path, items))
            yield path, row
        if sources:
            roots.append(sources)


def traverse(seeds, existing, max_depth, max_new_targets, outgoing, visible_edges, *, checkpoint=lambda: None, prepare_layer=None):
    """Walk breadth-first with a shared scan budget and fair root scheduling.

    The adapter reads raw occurrences and then projects a batch against current
    permissions. Unreadable and unresolved targets never enter the frontier.
    """
    if not 0 <= max_depth <= MAX_DEPTH or not 0 <= max_new_targets <= MAX_NEW_TARGETS:
        raise ValueError("invalid reference traversal budget")
    seeds = tuple(dict.fromkeys(seeds))
    result = TraversalResult([], defaultdict(list), 0, [])
    frontier = [Path(node, ()) for node in seeds]
    visited = {(node, node) for node in seeds}
    selected = set(existing)
    inspected = 0

    def stop(reason):
        if reason not in result.stop_reasons:
            result.stop_reasons.append(reason)

    for depth in range(1, max_depth + 1):
        if not frontier:
            break
        if prepare_layer is not None:
            checkpoint()
            prepare_layer({path.edges[-1].target if path.edges else path.root for path in frontier})
        rows = _layer_rows(frontier, outgoing)
        frontier = []
        signatures = set()
        while True:
            checkpoint()
            remaining = MAX_OCCURRENCES - inspected
            page = list(islice(rows, min(128, remaining + 1)))
            if len(page) > remaining:
                stop("scan_budget")
                page = page[:remaining]
            if not page:
                break
            inspected += len(page)
            projected = visible_edges(tuple(row for _, row in page))
            for (path, _), edge in zip(page, projected, strict=True):
                if edge is None:
                    continue
                # The current path controls cycle detection. The visited set
                # bounds expansion without discarding alternative attributions.
                target = edge.target
                if target == path.root or any(item.target == target for item in path.edges):
                    continue
                candidate = Path(path.root, (*path.edges, edge))
                signature = path.root, tuple(
                    (item.step["reference_id"], item.step.get("direction", "outgoing"))
                    for item in candidate.edges
                )
                if signature in signatures:
                    continue
                signatures.add(signature)
                result.reached_depth = depth
                if target not in selected:
                    if len(result.added) < max_new_targets:
                        selected.add(target)
                        result.added.append(target)
                    else:
                        stop("result_limit")
                if target in selected and len(result.paths[target]) < MAX_PATHS:
                    result.paths[target].append(candidate)
                visit = path.root, target
                if edge.leaf or visit in visited or depth == max_depth:
                    continue
                if len(visited) >= MAX_VISITS:
                    stop("scan_budget")
                    continue
                visited.add(visit)
                frontier.append(candidate)
            if "scan_budget" in result.stop_reasons and inspected >= MAX_OCCURRENCES:
                break
        if inspected >= MAX_OCCURRENCES and frontier:
            stop("scan_budget")
            break
    return result
