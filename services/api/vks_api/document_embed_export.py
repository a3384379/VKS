"""Expand only the content that belongs to the authorized frozen projection."""

from .document_embeds import embed_extension
from .exports import allow_artifact
from .knowledge_workbench_export import _collect_dependency_revisions
from .models import Artifact

_PLACEHOLDERS = {
    "cycle": "嵌入形成循环",
    "depth_limit": "已达到嵌套层数上限",
    "budget_limit": "已达到本篇展开上限",
    "missing_document": "找不到目标文档",
    "missing_section": "找不到准确章节",
    "ambiguous": "目标有多个候选",
    "out_of_scope": "本次导出未收录来源",
    "unavailable": "来源不可用",
    "unsupported": "来源格式暂不支持",
}


def _single_line(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def expanded_markdown(markdown, items, *, offset=0):
    """Keep the actual authored text around every exact embed position."""
    ordered, unplaced = [], []
    for item in items:
        source_range = item.get("source_range")
        if source_range and offset is not None:
            start, end = source_range["start_offset"] - offset, source_range["end_offset"] - offset
            if 0 <= start < end <= len(markdown):
                ordered.append((start, end, item))
                continue
        unplaced.append(item)
    result = []
    cursor = 0
    for start, end, item in sorted(ordered, key=lambda row: row[:2]):
        if start < cursor:
            continue
        result.extend((markdown[cursor:start], _card(item)))
        cursor = end
    result.append(markdown[cursor:])
    result.extend(_card(item) for item in unplaced)
    return "".join(result)


def _card(item):
    source = item.get("target") or {}
    names = " / ".join(
        title for key in ("target_document_title", "target_section_title") if (title := _single_line(item.get(key)))
    )
    revision = source.get("section_revision_id") or source.get("document_revision_id")
    label = "内容嵌入"
    if names:
        label += " · " + names
    if version := _single_line(item.get("target_release_no")):
        label += " · 保存版 " + version
    if revision:
        label += " · " + revision
    status = _PLACEHOLDERS.get(item["render_state"]) or _PLACEHOLDERS.get(item["resolution_status"])
    text = item.get("markdown")
    if text is not None:
        body = expanded_markdown(text, item["dependencies"], offset=item.get("target_markdown_offset"))
    else:
        body = status or ""
    quote = "\n".join("> " + line if line else ">" for line in (label + "\n\n" + body).splitlines())
    return "\n\n" + quote + "\n\n"


def export_embedding_text(service, s, actor, release, capabilities, rows):
    documents = {row.id: row.content for entity, row, _ in rows if entity.type == "document"}
    sections = {row.id for entity, row, _ in rows if entity.type == "section"}
    projection = embed_extension(
        service,
        s,
        actor,
        release,
        documents,
        section_revision_ids=sections,
        allow_revision=lambda row: allow_artifact(
            s.get(Artifact, row.artifact_id) if row.artifact_id else None, capabilities, s
        ),
    )
    if projection is None:
        return {}, set()
    expanded = {
        rid: expanded_markdown(documents[rid], data["items"])
        for rid, data in projection["documents"].items()
        if data["items"]
    }
    return expanded, _collect_dependency_revisions(s, projection)


def portable_embeds(service, s, actor, release, capabilities, rows, portable_references):
    """Keep explicit edits and authorized origin commitments alongside the Markdown."""
    from .document_embed_archive import PortableEmbedArchive
    from .document_embeds import _sidecar
    from .reading import artifact_policy

    if not portable_references:
        return None, set(), set(), False
    by_key = {item["documentKey"]: item for item in portable_references}
    documents = {entity.stable_key: (row, artifact) for entity, row, artifact in rows if entity.type == "document"}
    sections = {row.id for entity, row, _ in rows if entity.type == "section"}

    def portable_revision(row):
        artifact = s.get(Artifact, row.artifact_id) if row.artifact_id else None
        return allow_artifact(artifact, capabilities, s) and not (
            artifact and artifact_policy(s, artifact)["requires_trace_read"]
        )

    projection = embed_extension(
        service,
        s,
        actor,
        release,
        [row.id for row, _ in documents.values()],
        section_revision_ids=sections,
        allow_revision=portable_revision,
    )
    if projection is None:
        return None, set(), set(), False

    archive = PortableEmbedArchive(service, s, actor, release, capabilities)
    dependencies = {}
    records = []
    confidential = False
    for key, ref in by_key.items():
        row, artifact = documents[key]
        declarations, suppressed = _sidecar(row)
        if not declarations and not suppressed:
            continue
        visible = {r["id"] for r in ref["sidecar"]["declarations"]}
        actual = {item["reference_id"]: item for item in projection["documents"].get(row.id, {}).get("items", ())}
        selected = []
        for declaration in declarations:
            rid = declaration["reference_id"]
            if rid not in visible:
                continue
            item = actual.get(rid, {})
            target = item.get("target")
            if not target:
                selector = {"status": item.get("resolution_status", "out_of_scope")}
            elif declaration["mode"] == "follow_scope":
                selector = {key: target[key] for key in ("document_key", "section_key")}
            else:
                selector = archive.add(item)
                if selector is None:
                    selector = {"status": "out_of_scope"}
                elif item.get("markdown") is not None:
                    identity = (selector["origin_manifest_sha256"], selector["content_sha256"])
                    dependencies[identity] = {
                        "origin_manifest_sha256": identity[0],
                        "content_sha256": identity[1],
                        "markdown": item["markdown"],
                    }
            selected.append(dict(declaration, target=selector))
        records.append(
            {
                "documentKey": key,
                "artifactPath": ref["artifactPath"],
                "artifactSha256": artifact.sha256,
                "markdownSha256": ref["sidecar"]["markdown_sha256"],
                "declarations": selected,
                "suppressedReferenceIds": [rid for rid in suppressed if rid in visible],
            }
        )
        confidential |= artifact.sensitivity == "confidential" or artifact_policy(s, artifact)["requires_source_read"]
    if not records:
        return None, set(), set(), False
    return (
        {
            "documents": records,
            "dependencies": list(dependencies.values()),
            "origins": archive.records(),
        },
        archive.revisions,
        archive.artifacts,
        confidential or archive.confidential,
    )
