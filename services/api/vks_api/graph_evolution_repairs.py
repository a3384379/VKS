"""Align exact citations and prepare reviewed corrections to a graph revision."""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from .business_graph_contracts import BusinessGraphInput, GraphEvidenceInput, indexed
from .business_graphs import graph_gap_key
from .graph_evolution_contracts import (
    EvidenceAffectedField,
    EvidenceReview,
    EvidenceTransfer,
    GraphChangeGroup,
    Passage,
    PublishedRule,
)
from .graph_evolution_projection import evidence_for, group_id, rule_text
from .service import DomainError, canonical, sha

COLLECTIONS = {
    "scenarios": ("scenario", "label"), "steps": ("step", "label"),
    "transitions": ("transition", "outcome"), "data_objects": ("data_object", "label"),
    "effects": ("effect", "condition"), "impacts": ("impact", "label"), "gaps": ("gap", "question"),
}


@dataclass
class CitationAlignment:
    original: GraphEvidenceInput
    current: GraphEvidenceInput | None
    review: EvidenceReview | None = None
    hidden: bool = False
    candidate: GraphEvidenceInput | None = None


def unique_passage(document, section, quote):
    content = section.content
    start = content.find(quote)
    if start < 0 or content.find(quote, start + 1) >= 0 or not quote.strip():
        return None
    return Passage(document_revision_id=document.id, section_revision_id=section.id,
                   start=start, end=start + len(quote), quote=quote)


def local_context(section, passage):
    # Compare the enclosing paragraphs and their neighbors. A repeated phrase or a
    # condition added on a separate line immediately before it requires review.
    content = section.content
    spans = [0, *(match.end() for match in re.finditer(r"\n[ \t]*\n", content)), len(content)]
    first = bisect_right(spans, passage.start) - 1
    last = bisect_left(spans, passage.end) - 1
    blocks = tuple(" ".join(content[spans[index]:spans[index + 1]].split())
                   for index in range(max(0, first - 1), min(len(spans) - 1, last + 2)))
    return section.name, first > 0, blocks


def same_citation_context(chapter, current, previous, aligned):
    if current.content == chapter.content and current.name == chapter.name:
        return True
    return bool(previous and aligned and local_context(chapter, previous) == local_context(current, aligned))


def stable_fragments(doc, chapter, target, current, claim):
    """Recognize a legacy summary only as pointers into a full review chapter.

    Never convert a discontinuous claim to a Passage. Every complete sentence,
    its neighbours, order, and the entire intervening original must agree.
    """
    if not claim or claim in chapter.content or claim in current.content:
        return ()
    parts = re.split(r"(?<=[。！？!?]) +", claim)
    if not 2 <= len(parts) <= 8 or any(not part.endswith(tuple("。！？!?")) for part in parts):
        return ()
    old, new = [], []
    for part in parts:
        if not part.strip() or part != part.strip():
            return ()
        left, right = unique_passage(doc, chapter, part), unique_passage(target, current, part)
        if not left or not right or (old and (old[-1].end >= left.start or new[-1].end >= right.start)):
            return ()
        if any(p.start and source.content[p.start - 1] not in "。！？!?：:\r\n " for p, source in (
            (left, chapter), (right, current),
        )):
            return ()
        if local_context(chapter, left) != local_context(current, right):
            return ()
        old.append(left)
        new.append(right)
    if chapter.content[old[0].start:old[-1].end] != current.content[new[0].start:new[-1].end]:
        return ()
    return tuple(new)


def affected_fields(graph):
    rows = [(graph, "graph", graph.graph_key, graph.title)]
    rows.extend((row, kind, row.key if kind != "gap" else "gap-" + graph_gap_key(graph.graph_key, row), getattr(row, label))
                for collection, (kind, label) in COLLECTIONS.items() for row in getattr(graph, collection))
    return {
        (kind, identity): EvidenceAffectedField(kind=kind, key=identity, label=label,
                                               remaining_evidence_keys=row.evidence_keys)
        for row, kind, identity, label in rows
    }


def inspect_citations(evolution, s, actor, pid, base, origin, target):
    ids = {str(value) for item in base.evidence for value in (item.document_revision_id, item.section_revision_id)}
    original = {row.id: (entity.id, row) for entity, row in evolution._rows(s, actor, pid, origin.choices, ids)}
    if hasattr(target.choices, "prefetch"):
        target.choices.prefetch(entity for entity, _ in original.values())
    wanted = {target.choices.get(entity) for entity, _ in original.values()} - {None}
    visible = {row.id for _, row in evolution.graphs.links._rows(
        s, actor, pid, target.choices, types={"document", "section"}, revision_ids=wanted,
    )}
    members = {(doc.id, entity.id): (doc, section)
               for doc, entity, section in evolution._sources(s, actor, pid, target.choices, wanted)}
    alignments = {}
    for ref in base.evidence:
        if str(ref.document_revision_id) not in original or str(ref.section_revision_id) not in original:
            raise DomainError("VKS_FORBIDDEN", "当前图谱的部分依据无法重新读取", 403)
        doc_id, doc = original[str(ref.document_revision_id)]
        chapter_id, chapter = original[str(ref.section_revision_id)]
        target_doc = target.choices.get(doc_id)
        target_chapter = target.choices.get(chapter_id)
        if any(rid and rid not in visible for rid in (target_doc, target_chapter)):
            alignments[ref.key] = CitationAlignment(ref, None, hidden=True)
            continue
        aligned = previous = candidate = None
        status = "removed"
        member = members.get((target_doc, chapter_id))
        if member is not None and member[1].id == target_chapter:
            saved_doc, current = member
            rebased = ref.model_copy(update={
                "document_revision_id": UUID(saved_doc.id), "section_revision_id": UUID(current.id),
                "content_sha256": current.content_sha256,
            })
            if rebased == ref:
                alignments[ref.key] = CitationAlignment(ref, ref)
                continue
            previous = unique_passage(doc, chapter, ref.claim)
            aligned = unique_passage(saved_doc, current, ref.claim)
            from .graph_review_sources import same_scope

            if (same_scope(doc, saved_doc, chapter, current)
                    and chapter.content_sha256 == ref.content_sha256
                    and same_citation_context(chapter, current, previous, aligned)):
                status = "moved"
            elif ref.claim in current.content and aligned is None:
                status = "ambiguous"
            else:
                status = "changed"
            if status != "moved":
                if current.content.strip():
                    candidate = rebased.model_copy(update={"claim": current.content.strip()[:480]})
                rebased = None
        else:
            previous = unique_passage(doc, chapter, ref.claim)
            rebased = None
        review = EvidenceReview(
            key=ref.key, origin_release_id=origin.release.id, state=status,
            document_label=doc.name, section_label=chapter.name, quote=ref.claim,
            previous_passage=previous, aligned_passage=aligned if status == "moved" else None, affected=[],
        )
        alignments[ref.key] = CitationAlignment(ref, rebased, review, candidate=candidate)
    reviews = {key: item.review for key, item in alignments.items() if item.review}
    if reviews:
        by_citation = defaultdict(list)
        for field in affected_fields(base).values():
            for key in field.remaining_evidence_keys:
                if key in reviews:
                    by_citation[key].append(field.model_copy(update={
                        "remaining_evidence_keys": [other for other in field.remaining_evidence_keys if other != key],
                    }))
        for key, review in reviews.items():
            review.affected = by_citation[key]
    return alignments


def describe_repair(base, change, alignment, section):
    review = alignment.review
    return GraphChangeGroup(
        id=group_id(change), change=change, step_label="核对失效依据", document_label=review.document_label,
        section_label=review.section_label, content_sha256=section.content_sha256 if section else alignment.original.content_sha256,
        before=review.quote, before_fingerprint=sha(canonical([base.release_id.hex, review.model_dump(mode="json")])),
        after=change.source.quote if change.source else "撤回这段依据及失去支持的事实",
        evidence_review=review,
    )


def change_statement(action, previous, current):
    matches = list(re.finditer(r"^" + re.escape(previous) + r"$", action, re.MULTILINE))
    if len(matches) != 1:
        raise DomainError("VKS_STATE_CONFLICT", "原规则已在其他编辑中改动或重复，需要核对动作正文", 409)
    start, end = matches[0].span()
    if not current:
        if start:
            start -= 1
        elif end < len(action):
            end += 1
    return action[:start] + current + action[end:]


def revise_rule_text(rules, step, expired, replacement):
    linked = [item for item in rules if item.step_key == step["key"] and item.evidence_key == expired.key]
    separated = False
    for item in linked:
        others = [row for row in rules if row.step_key == step["key"] and row.statement == item.statement
                  and row.evidence_key in step["evidence_keys"] and row.evidence_key != item.evidence_key]
        if others:
            separated = True
            if item.inserted:
                others[0].inserted = True
                item.inserted = False
        elif item.inserted:
            separated = True
            new_statement = item.statement
            if replacement and item.statement.endswith(expired.claim):
                new_statement = item.statement.removesuffix(expired.claim) + replacement.claim
            elif replacement is None:
                new_statement = ""
            step["action"] = change_statement(step["action"], item.statement, new_statement)
            if replacement:
                item.statement = new_statement
    if replacement and step["action"] == expired.claim and expired.key in step["evidence_keys"]:
        step["action"] = replacement.claim
    return separated


def remove_unsupported(data):
    step_keys = {step["key"] for step in data["steps"]}
    object_keys = {record["key"] for record in data["data_objects"]}
    data["transitions"] = [edge for edge in data["transitions"] if {edge["from_step"], edge["to_step"]} <= step_keys]
    edges = {edge["key"]: edge for edge in data["transitions"]}
    data["effects"] = [item for item in data["effects"] if item["step_key"] in step_keys and item["object_key"] in object_keys]
    effects = {item["key"] for item in data["effects"]}
    for scene in data["scenarios"]:
        for name, index in (("step_keys", step_keys), ("transition_keys", edges), ("terminal_steps", step_keys)):
            scene[name] = [key for key in scene[name] if key in index]
    scenes = {scene["key"]: set(scene["step_keys"]) for scene in data["scenarios"]}
    data["impacts"] = [item for item in data["impacts"] if item["source_step_key"] in scenes.get(item["scenario_key"], ())
                       and set(item["source_effect_keys"]) <= effects]
    targets = {data["graph_key"]} | {item["key"] for name in ("modules", *COLLECTIONS) if name != "gaps" for item in data[name]}
    data["gaps"] = [item for item in data["gaps"] if item["target_key"] in targets]


def apply_repairs(base, groups, alignments, rules):
    data = base.model_dump(mode="json")
    rules = [row.model_copy() for row in rules]
    proofs = indexed(base.evidence)
    valid = {key: alignment.current for key, alignment in alignments.items() if alignment.current}
    transfers = []
    for group in sorted(groups, key=lambda group: group.change.action == "withdraw"):
        change = group.change
        old = proofs[change.evidence_key]
        replacement = None
        if change.source is not None:
            replacement = evidence_for(group).model_copy(update={"key": old.key})
            proofs[old.key] = replacement
            valid[old.key] = replacement
        else:
            del proofs[old.key]
            valid.pop(old.key, None)
        affected = set(change.independent_evidence_keys)
        if not affected <= valid.keys():
            raise DomainError("VKS_INVALID_EVIDENCE", "选择的独立依据未在目标资料版本中得到核验", 422)

        for name in ("graph", *COLLECTIONS):
            retained = []
            for row in [data] if name == "graph" else data[name]:
                if old.key not in row["evidence_keys"]:
                    retained.append(row)
                    continue
                separate_rule = name == "steps" and revise_rule_text(rules, row, old, replacement)
                if name == "steps" and row.get("knowledge"):
                    attached = [item for item in row["knowledge"] if item["evidence_key"] == old.key]
                    if replacement:
                        for item in attached:
                            item["text"] = replacement.claim
                            if item["condition"] and item["condition"] not in replacement.claim:
                                item["condition"] = None
                    elif attached:
                        row["knowledge"] = [item for item in row["knowledge"] if item["evidence_key"] != old.key]
                        separate_rule = True
                if replacement:
                    if name == "impacts" and row["basis"] == old.claim:
                        row["basis"] = replacement.claim
                    retained.append(row)
                    continue
                remaining = [key for key in row["evidence_keys"] if key != old.key]
                if remaining and (separate_rule or affected.intersection(remaining)):
                    if name == "steps" and row["action"] == old.claim and all(
                        key not in valid or valid[key].claim != old.claim for key in remaining
                    ):
                        raise DomainError("VKS_STATE_CONFLICT", "当前动作直接使用失效原句，请为该动作补证", 409)
                    row["evidence_keys"] = remaining
                    retained.append(row)
                elif remaining:
                    raise DomainError("VKS_STATE_CONFLICT", "部分受影响字段仍有其他依据，请核对并明确选择独立依据", 409)
            if name == "graph":
                if not retained:
                    raise DomainError("VKS_STATE_CONFLICT", "图谱说明仍需要有效依据，请为这条引用补证", 409)
            else:
                data[name] = retained
        if replacement is None:
            rules = [rule for rule in rules if rule.evidence_key != old.key]
        transfers.append(EvidenceTransfer(
            origin_release_id=base.release_id, original=old, current=replacement,
            previous_passage=alignments[old.key].review.previous_passage, current_passage=change.source,
        ))
    data["evidence"] = [ref.model_dump(mode="json") for ref in proofs.values()]
    remove_unsupported(data)
    try:
        projected = BusinessGraphInput.model_validate(data)
    except ValidationError:
        raise DomainError("VKS_STATE_CONFLICT", "撤回后有主流程、场景或关联失去支持，请补证或先核对相关结构", 409) from None
    return projected, transfers, rules


def rules_after(base, groups, bindings):
    steps = indexed(base.steps)
    result = {(row.step_key, row.evidence_key, row.statement): row for row in bindings
              if row.step_key in steps and row.evidence_key in steps[row.step_key].evidence_keys}
    for group in groups:
        if group.change.kind != "rule" or group.change.knowledge_kind:
            continue
        change = group.change
        statement = rule_text(change)
        key = evidence_for(group).key
        identity = (change.step_key, key, statement)
        if identity not in result:
            result[identity] = PublishedRule(
                evidence_key=key, step_key=change.step_key, statement=statement,
                inserted=group.before != group.after and not any(
                    row.step_key == change.step_key and row.statement == statement and row.inserted for row in result.values()
                ),
            )
    return list(result.values())
