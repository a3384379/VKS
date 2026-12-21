"""Merge a handbook directory without interpreting content or overwriting draft-only paths."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath

from .service import sha


def moved_members(previous, files, incoming):
    # A missing file alone never means delete. Only an unambiguous relocation
    # of identical, unedited source bytes can reuse an existing document.
    before, after = Counter(previous.values()), Counter(incoming.values())
    missing = {digest: path for path, digest in previous.items() if path not in incoming}
    return {
        path: old for path, digest in incoming.items()
        if path not in files and (old := missing.get(digest)) in files
        and before[digest] == after[digest] == 1 and sha(files[old]) == digest
    }


def merge_directory(previous, paths, members=(), moves=None):
    """Use declared groups first. For older clients infer only unique sibling groups."""
    moves = moves or {}
    renamed = {old: new for new, old in moves.items()}
    available = set(paths)
    # Explicit zero means the current TOC omits this embedded article.
    # None is a legacy client without directory knowledge.
    assigned = {item.path for item in members if item.group == 0}
    categories, declared = [], {}
    for item in members:
        if not item.group:
            continue
        if item.group not in declared:
            declared[item.group] = len(categories)
            categories.append(dict(name=item.category, paths=[], flat=True))
        categories[declared[item.group]]["paths"].append(item.path)
        assigned.add(item.path)

    by_name = defaultdict(list)
    for i, group in enumerate(categories):
        by_name[group["name"]].append(i)
    for group in previous.get("categories", []):
        retained = []
        for path in group["paths"]:
            path = renamed.get(path, path)
            if path in available and path not in assigned:
                retained.append(path)
                assigned.add(path)
        if retained:
            same = by_name[group["name"]]
            if len(same) == 1:
                categories[same[0]]["paths"].extend(retained)
            else:
                categories.append({**group, "paths": retained})

    folders = defaultdict(set)
    for i, group in enumerate(categories):
        for path in group["paths"]:
            folders[PurePosixPath(path).parent].add(i)
    order = list(dict.fromkeys(
        [item.path for item in members if item.group is not None]
        + [renamed.get(p, p) for p in previous.get("order", []) if renamed.get(p, p) in available]
        + list(paths)
    ))
    for path in order:
        parent = PurePosixPath(path).parent
        if path not in assigned and len(parent.parts) > 1 and len(folders[parent]) == 1:
            categories[next(iter(folders[parent]))]["paths"].append(path)
    return {"order": order, "categories": categories}
