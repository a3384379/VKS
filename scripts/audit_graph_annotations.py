"""Read an authorized authoring result and preview reversible knowledge edits offline."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/api"))

from vks_api.graph_review_policy import noisy_annotation
from vks_api.graph_source_text import non_fact


def preview(context, confirmed=(), restricted=()):
    graph = context["graph"]
    sources = {ref["key"]: ref for ref in graph["evidence"]}
    selected = set(confirmed)
    issues, edits, restore = [], {}, {}
    referenced = set(graph.get("evidence_keys", ()))
    for collection in ("modules", "steps", "scenarios", "transitions", "data_objects", "impacts", "effects", "gaps"):
        for row in graph.get(collection, ()):
            referenced.update(row.get("evidence_keys", ()))
    for step in graph["steps"]:
        seen, keep = set(), []
        for entry in step.get("knowledge", ()):
            key = entry["evidence_key"]
            referenced.add(key)
            identity = tuple(" ".join((entry.get(k) or "").split()) for k in ("kind", "condition", "text"))
            reason = non_fact(entry["text"])
            if identity in seen:
                reason = "duplicate"
            elif not reason and noisy_annotation(entry["text"], step):
                reason = "check_scope"
            seen.add(identity)
            if reason:
                digest = json.dumps([context["graph_version"], step["key"], entry], sort_keys=True)
                token = hashlib.sha256(digest.encode()).hexdigest()
                issues.append({"issue": reason, "step": step["key"], "evidence_key": key, "confirmation": token})
                if token in selected:
                    selected.remove(token)
                    continue
            keep.append(entry)
        if keep != step.get("knowledge", []):
            edits[step["key"]] = {"knowledge": keep}
            restore[step["key"]] = {"knowledge": step["knowledge"]}
    if selected:
        raise ValueError("选择已过期或未命中，请回读当前编辑稿重新预览")
    for reason, keys in (
        ("unreferenced", sources.keys() - referenced), ("unresolved", referenced - sources.keys()),
        ("stale", context.get("pending_evidence", {})), ("restricted", sources.keys() & set(restricted)),
    ):
        issues.extend({"issue": reason, "evidence_key": k} for k in sorted(keys))
    result = {"issues": issues, "base_graph_version": context["graph_version"]}
    if edits:
        result.update(patch={"upsert": {"steps": edits}}, rollback_patch={"upsert": {"steps": restore}})
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("context", type=Path)
    parser.add_argument("--confirm", action="append", default=[])
    parser.add_argument("--restricted", action="append", default=[])
    args = parser.parse_args()
    body = json.loads(args.context.read_text(encoding="utf-8"))
    print(json.dumps(preview(body.get("data", body), args.confirm, args.restricted), ensure_ascii=False, indent=2))
