"""Attach checked excerpts to their graph's exact workspace chapter."""

import posixpath
import re
from urllib.parse import quote

from sqlalchemy import select

from .document_references import body_hash
from .documents import DocumentService
from .knowledge_assessments import require_current_assessment
from .knowledge_graph_batches import prepare_graph_writes
from .knowledge_maintenance_models import KnowledgeMaintenanceRun
from .models import Entity, Revision, Selection
from .reading import revision_policy
from .service import canonical, sha


def chapter_for(service, s, actor, pid, aid, evidence, selected):
    old = s.get(Revision, str(evidence.document_revision_id))
    original = s.get(Revision, str(evidence.section_revision_id))
    if not old or not original or old.entity_id not in selected:
        return
    row = s.get(Revision, selected[old.entity_id])
    if not service._visible_revision(s, actor, pid, row) or any(revision_policy(s, row).values()):
        return
    if (row.metadata_json.get("material_path") or "").startswith("graph-supplements/"):
        return
    parts = DocumentService._sections(s, s.get(Entity, row.entity_id), row, aid)
    if not all(service._visible_revision(s, actor, pid, p) for p in parts):
        return
    # A matching title alone is insufficient after a replacement or split.
    for part in parts:
        if part.entity_id != original.entity_id or part.entity_id in row.metadata_json.get("locked_section_ids", []):
            continue
        heading = part.content.partition("\n")[0]
        if not re.match(r"^#{1,6} +\S", heading) or heading != original.content.partition("\n")[0]:
            continue
        if row.content.count(part.content) == 1 and not any(revision_policy(s, part).values()):
            return row, part


def on_topic(heading, source_title, quote):
    # Model citations can be verbatim yet concern an entirely different module.
    # Strip generic suffixes before tokenizing so "催缴设置" and "收费设置"
    # cannot match just because both describe configuration.
    def terms(text):
        clean = re.sub("设置|管理|记录|列表|详情|操作|说明|业务|处理|页面|查询|新增|修改|数据|流程|异常|系统|功能|服务端|权限", " ", text)
        return set(re.findall(r"(?=([一-鿿]{2}))", clean)) | set(re.findall(r"[a-z][a-z0-9_]{2,}", clean.lower()))

    return bool(terms(heading) & terms(source_title + " " + quote))


def excerpt_lines(s, row, assessment, escape, heading):
    base = row.metadata_json.get("material_path")
    lines = []
    for item, ref in zip(assessment["quotes"], assessment["evidence_refs"], strict=True):
        source = s.get(Revision, ref["document_revision_id"])
        part = s.get(Revision, ref["section_revision_id"]) if ref.get("section_revision_id") else source
        value = item["quote"].strip()
        if (
            source.entity_id == row.entity_id
            or not 8 <= len(value) <= 400
            or value not in part.content
            or any(revision_policy(s, source).values())
            or any(revision_policy(s, part).values())
            or "**资料原文**" in value
            or "vks:note" in value
        ):
            continue
        path = source.metadata_json.get("material_path")
        raw_title = source.content.partition("\n")[0].lstrip("# ").strip()[:90]
        if not on_topic(heading, raw_title, value):
            continue
        title = escape(raw_title or "依据")
        if base and path and all(not p.startswith("/") and ".." not in p.split("/") for p in (base, path)):
            relative = posixpath.relpath(path, posixpath.dirname(base) or ".")
            title = f"[{title}]({quote(relative, safe='/._-')})"
        line = "> **资料原文** · " + escape(" ".join(value.split())) + " — " + title
        if line not in lines:
            lines.append(line)
    return lines


def revise(text, key, title, lines, previous):
    start = f"<!-- vks:note:{key} -->"
    end = f"<!-- /vks:note:{key} -->"
    note = "\n".join([start, "**" + title + "**", "", "\n\n".join(lines), end])
    if previous:
        if text.count(start) != 1 or text.count(end) != 1:
            return
        old = text[text.index(start) : text.index(end) + len(end)]
        if sha(old) != previous or note == old:
            return
        return text.replace(old, note, 1), sha(note)
    if start in text or end in text or len(re.findall(r"(?m)^\s{0,3}(?:```|~~~)", text)) % 2:
        return
    return text.rstrip() + "\n\n" + note + text[len(text.rstrip()) :], sha(note)


def graph_plan(executor, actor, pid, aid, scope, origin, issues, decisions, escape):
    if not decisions:
        return
    service = executor.service
    subjects = {(graph, gap.key): gap for _, graph, gap in issues}
    with executor.reader.db() as s:
        _, run, _, config = executor._fence(s)
        selected = dict(
            s.execute(
                select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == aid)
            ).all()
        )
        previous = {}
        for checkpoint in s.scalars(
            select(KnowledgeMaintenanceRun.checkpoint_json)
            .where(KnowledgeMaintenanceRun.rule_id == run.rule_id)
            .order_by(KnowledgeMaintenanceRun.created_at.desc())
        ):
            if checkpoint.get("new_revision_ids"):
                for key, digest in checkpoint.get("note_hashes", {}).items():
                    previous.setdefault(key, digest)
        writes, hashes, changes = {}, {}, []
        used_parts = set()
        for decision in decisions:
            a = require_current_assessment(service, s, actor, pid, decision["assessment_id"])
            subject = a["subject"]
            gap = subjects.get((subject["graph_key"], subject["gap_key"]))
            if not gap or not gap.evidence:
                continue
            # Multiple independent chapters are ambiguous. Never pick an arbitrary target.
            targets = {(str(e.document_revision_id), str(e.section_revision_id)) for e in gap.evidence}
            if len(targets) != 1:
                continue
            target = chapter_for(service, s, actor, pid, aid, gap.evidence[0], selected)
            if not target:
                continue
            row, part = target
            if part.id in used_parts or len(writes) >= config.limits.max_documents:
                continue
            key = sha(canonical([row.entity_id, part.entity_id, subject["graph_key"], gap.target_key, gap.question]))
            lines = excerpt_lines(s, row, a, escape, part.content.partition("\n")[0])
            if not lines:
                continue
            revised = revise(part.content, key, escape(" ".join(gap.question.split())), lines, previous.get(key))
            if not revised:
                continue
            text, hashes[key] = revised
            used_parts.add(part.id)
            write = writes.setdefault(
                row.id,
                {
                    "document_id": row.entity_id,
                    "base_revision_id": row.id,
                    "expected_body_sha256": body_hash(row),
                    "row_version": row.metadata_json.get("row_version", 1),
                    "assessment_ids": [],
                    "markdown": row.content,
                    "reason": "按图谱关联章节整理可核验的跨文档依据",
                },
            )
            write["markdown"] = write["markdown"].replace(part.content, text, 1)
            write["assessment_ids"].append(a["assessment_id"])
            changes.append(
                {
                    "base": row.id,
                    "section": part.id,
                    "assessment": a["assessment_id"],
                    "kind": "refresh" if key in previous else "supplement",
                    "key": key,
                }
            )
    if not writes:
        return
    plan, selected = prepare_graph_writes(
        executor,
        actor,
        pid,
        {
            "analysis_set_id": aid,
            "expected_selection_version": scope["selection_version"],
            "writes": list(writes.values()),
            "mode": "atomic",
        },
        origin,
        notes=True,
    )
    if not plan:
        return
    changes = [change for change in changes if change["base"] in selected]
    hashes = {change["key"]: hashes[change["key"]] for change in changes}
    executor._change(lambda s, j, r, a, c, state: state.update(note_hashes=hashes, note_changes=changes))
    return plan


def note_changes(service, s, actor, pid, checkpoint, visible_ids, assessments):
    """Render receipts only from visible immutable before/after revisions."""
    if not visible_ids or not checkpoint.get("note_changes"):
        return []
    revisions = {r.entity_id: r for r in s.scalars(select(Revision).where(Revision.id.in_(visible_ids)))}
    changes = []
    for change in checkpoint["note_changes"]:
        base = s.get(Revision, change["base"])
        part = s.get(Revision, change["section"])
        if (
            change["assessment"] not in assessments
            or not service._visible_revision(s, actor, pid, base)
            or not service._visible_revision(s, actor, pid, part)
            or base.entity_id not in revisions
        ):
            continue
        current = revisions[base.entity_id]
        key = change["key"]

        def excerpt(text, key=key):
            _, _, rest = text.partition(f"<!-- vks:note:{key} -->")
            content, end, _ = rest.partition(f"<!-- /vks:note:{key} -->")
            return (
                re.sub(
                    r"\[([^\]]+)\]\([^)]*\)", r"\1", content.replace("> **资料原文** · ", "").replace("**", "")
                ).strip()[:480]
                if end
                else ""
            )

        if after := excerpt(current.content):
            changes.append(
                {
                    "document_id": base.entity_id,
                    "title": base.content.partition("\n")[0].lstrip("# ")[:160],
                    "section": part.content.partition("\n")[0].lstrip("# ")[:160],
                    "kind": change["kind"],
                    "before": excerpt(base.content),
                    "after": after,
                    "assessment_id": change["assessment"],
                }
            )
    return changes
