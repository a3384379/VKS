"""Compare immutable source inventories within an authorized scope."""

import os
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from .snapshots import CollectionError, Snapshot, collect_directory, collect_git, collect_svn


def inventory(snapshot: Snapshot):
    return {path: sha256(raw).hexdigest() for path, raw in sorted(snapshot.files.items())}


def snapshot_delta(before, after, *, scope_before, scope_after, confirmed_empty=False):
    """Changes are observations about bytes, never automatic knowledge deletions."""
    if scope_before != scope_after:
        raise CollectionError("VKS_SYNC_SCOPE_CHANGED", "授权范围变化，请重新建立完整基线")
    added, removed = set(after) - set(before), set(before) - set(after)
    changed = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    added_by_hash = defaultdict(list)
    for path in added:
        added_by_hash[after[path]].append(path)
    before_counts, after_counts = Counter(before.values()), Counter(after.values())
    moves = []
    for old in sorted(removed):
        digest = before[old]
        targets = added_by_hash.get(digest, ())
        if targets and before_counts[digest] == after_counts[digest] == 1:
            moves.append({"from": old, "to": targets[0], "sha256": digest})
    moved_old, moved_new = {m["from"] for m in moves}, {m["to"] for m in moves}
    shrink = len(before) >= 10 and len(removed) / len(before) >= 0.25 and (bool(after) or not confirmed_empty)
    return {
        "added": sorted(added - moved_new),
        "removed": sorted(removed - moved_old),
        "modified": changed,
        "moved": moves,
        "unchanged": sum(before[p] == after[p] for p in set(before) & set(after)),
        "previous_file_count": len(before),
        "current_file_count": len(after),
        "scope_anomaly": shrink,
        "has_changes": bool(added or removed or changed),
        "unknowns": ["字节变化未必表示业务规则变化；大规模缺失需要人工核对采集范围"] if shrink else [],
    }


def collect_authorized(root, consent_root, provider="directory", revision=None):
    if provider == "svn":
        return collect_svn(root, revision or "", allowed_roots=(consent_root,))
    requested, authorized = Path(root).absolute(), Path(consent_root).resolve(strict=True)
    if os.name == "nt" and any(
        getattr(part.lstat(), "st_file_attributes", 0) & 0x400 for part in (requested, *requested.parents)
    ):
        raise CollectionError("VKS_FORBIDDEN", "授权目录不能经由 Windows 重解析点或目录联接跳转")
    if requested.is_symlink() or requested.resolve(strict=True) != authorized:
        raise CollectionError("VKS_FORBIDDEN", "采集根目录与本次显式授权不一致")
    if provider == "directory":
        return collect_directory(authorized)
    if provider == "git":
        if not revision:
            raise CollectionError("VKS_INVALID_INPUT", "同步 Git 必须显式提供固定 ref")
        return collect_git(authorized, revision)
    raise CollectionError("VKS_INVALID_INPUT", "不支持的来源类型")
