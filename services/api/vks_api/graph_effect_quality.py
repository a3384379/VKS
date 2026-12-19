"""Evidence checks for machine-extracted effects. Keep authored nodes and stable identities."""

import re
from collections import Counter

FRAGMENT = re.compile(
    r"^(?:或(?!然)|与(?!会)|和(?!解|平|谐)|及(?!时)|的|并(?!发|行|购)|后到|这条|相应|所有|处理允许|时间谓词|人员和|同类场景|指定核对)|"
    r"必须|仅限|允许移除|已有账单|和随|\d+月账单"
)
GENERATED = re.compile(r"effect-[a-f0-9]{64}$")


def invalid_effect(label, operation, claims):
    if FRAGMENT.search(label):
        return "抽取结果含连接词、范围限定或指代，不能确定数据对象"
    if operation != "create":
        return
    # Inspect the clause containing the alleged creation. A failure elsewhere
    # in the same table is not evidence against a positive statement.
    mentions = [line for claim in claims for line in re.split(r"[。；\n|]", claim) if label in line]
    negative = re.compile(
        r"(?:生成|创建|新增)" + re.escape(label) + r"(?:失败|不能|不得|并非|不应|的经办)|"
        r"(?:不应|禁止|不得|不能|未能|无需|不会)(?:生成|创建|新增)" + re.escape(label)
    )
    if mentions and all(negative.search(line) for line in mentions):
        return "原文描述失败或禁止操作，不能作为新增依据"


def visible_effects(projection, scene, reached):
    graph = projection.graph
    protected = {key for x in graph.impacts for key in x.source_effect_keys}
    protected.update(gap.target_key for gap in graph.gaps)
    rows = []
    seen = set()
    for effect in graph.effects:
        if effect.step_key not in reached or not projection.supported(effect):
            continue
        display = projection._display_effect(scene, effect)
        label = display.display_label or projection.objects[effect.object_key].label
        inferred = (
            GENERATED.fullmatch(effect.key)
            and effect.evidence_keys
            and not display.display_label
            and not display.display_note
            and all(k.startswith("evolution-") for k in effect.evidence_keys)
        )
        if inferred and effect.key not in protected and effect.object_key not in protected:
            claims = [projection.evidence[key].claim for key in effect.evidence_keys]
            if invalid_effect(label, effect.operation, claims):
                continue
            identity = (
                effect.step_key,
                effect.object_key,
                effect.operation,
                effect.condition,
                effect.field,
                effect.timing,
                effect.before,
                effect.after,
                tuple(sorted(effect.evidence_keys)),
            )
            if identity in seen:
                continue
            seen.add(identity)
        rows.append((display, label, inferred))
    counts = Counter(label for _, label, _ in rows)
    for row, label, inferred in rows:
        if inferred and counts[label] > 1:
            step = graph.shown(scene, projection.steps[row.step_key])
            qualifier = row.field or step.label
            if row.condition and not row.condition.startswith(("原文未明确", "把", "将")):
                qualifier += " · " + row.condition
            row = row.model_copy(update={"display_label": (label + " · " + qualifier)[:200]})
        yield row


def repair_graph(graph):
    """Return a new validated graph. Keep evidence, manual overrides and referenced keys intact."""
    protected = {key for impact in graph.impacts for key in impact.source_effect_keys}
    protected.update(gap.target_key for gap in graph.gaps)
    protected.update(k[1:] for notes in graph.lettering.values() for k in notes if k.startswith("#"))
    objects = {o.key: o for o in graph.data_objects}
    sources = {e.key: e.claim for e in graph.evidence}
    removed, seen, effects = {}, set(), []
    for row in graph.effects:
        obj = objects[row.object_key]
        if (row.key not in protected and obj.key not in protected and GENERATED.fullmatch(row.key)
                and row.evidence_keys and all(k.startswith("evolution-") for k in row.evidence_keys)):
            reason = invalid_effect(obj.label, row.operation, [sources[k] for k in row.evidence_keys])
            identity = (row.step_key, row.object_key, row.operation, row.condition, row.field, row.timing,
                        row.before, row.after, tuple(sorted(row.evidence_keys)))
            if reason or identity in seen:
                removed[row.key] = row.object_key
                continue
            seen.add(identity)
        effects.append(row)
    if not removed:
        return graph
    orphaned = set(removed.values()) - {e.object_key for e in effects} - protected
    data = graph.model_dump(mode="json")
    data["effects"] = [e for e in data["effects"] if e["key"] not in removed]
    data["data_objects"] = [
        o for o in data["data_objects"] if o["key"] not in orphaned
        or not re.fullmatch(r"data-[a-f0-9]{64}", o["key"]) or o["correlation_keys"]
        or not all(k.startswith("evolution-") for k in o["evidence_keys"])
    ]
    return type(graph).model_validate(data)


def repair_workspace(service, s, actor, pid, aid):
    from .business_graph_authoring import GraphAuthoring
    from .business_graphs import BusinessGraphService
    from .service import DomainError
    from .versioning.commits import locked_head, working_analysis
    from .versioning.graphs import graph_revision

    service.require(s, actor, pid, "knowledge:edit")
    graphs = BusinessGraphService(service)
    if not locked_head(s, pid) or not (selection := graphs._selected_graphs(s, actor, pid, None, aid)):
        return []
    workspace = working_analysis(s, pid)
    if not workspace or workspace.id != aid:
        return []
    tree, root = selection
    author = GraphAuthoring(graphs)
    result = []
    for key, ref in list(tree.items(pid, root, "graphs")):
        record = tree.record(ref)
        try:
            graph = graph_revision(service, s, pid, record).graph
            if not any(GENERATED.fullmatch(e.key) for e in graph.effects):
                continue
            updated = repair_graph(graph)
            if updated is graph:
                continue
            target, context = author._read(s, actor, pid, key, record["release_id"], writing=True)
            if context.pending_evidence or graph != context.graph:
                continue
            author._validate_links(s, actor, pid, target, updated, selection=selection)
        except DomainError as error:
            if error.code in {"VKS_FORBIDDEN", "VKS_NOT_FOUND", "VKS_INVALID_EVIDENCE"}:
                continue
            raise
        proposal = author._proposal(actor, target, updated)
        author.generator._publish(pid, target, [proposal], session=s, actor=actor)
        result.append((key, len(graph.effects) - len(updated.effects)))
    return result
