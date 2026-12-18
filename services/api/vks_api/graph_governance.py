"""Scene-local structural edits. The original proof graph is never rewritten."""

from threading import Lock
from typing import Literal
from uuid import UUID

from .business_graph_contracts import GraphDigest, GraphKey, GraphRecord
from .graph_editions import digest, read, save
from .graph_evolution_projection import branch_text, effect_value
from .service import DomainError

_lock = Lock()
Kind = Literal["steps", "effects", "impacts", "transitions"]


class NodeEdit(GraphRecord):
    release_id: UUID
    base_graph_version: GraphDigest
    scene: GraphKey
    kind: Kind = "steps"
    target: GraphKey | None = None
    keep: GraphKey | None = None
    action: Literal["list", "preview", "apply", "restore"]
    version: GraphDigest | None = None
    rule_id: GraphDigest | None = None


def require(ok, message):
    if not ok:
        raise DomainError("VKS_STATE_CONFLICT", message, 409)


def path(service, pid, key, scene):
    return service.data_dir / "graph-node-rules" / digest([str(pid), key, scene]) / "active.json"


def rows(g, s, kind):
    if kind == "steps":
        return [r for r in g.steps if r.key in s.step_keys]
    if kind == "effects":
        return [r for r in g.effects if r.step_key in s.step_keys]
    if kind == "impacts":
        return [r for r in g.impacts if r.scenario_key == s.key]
    return [r for r in g.transitions if r.key in s.transition_keys]


def unique(items):
    return list(dict.fromkeys(items))


def stamp(row):
    return digest(row.model_dump(mode="json", exclude={"key", "evidence_keys", "knowledge"}))


def locate(items, ref):
    if not ref:
        return None
    matches = [x for x in items if stamp(x) == ref[1]]
    direct = next((x for x in items if x.key == ref[0]), None)
    if direct is not None:
        return direct if direct in matches else None
    return matches[0] if len(matches) == 1 else None


def protect(g, keys):
    require(not any(x.target_key in keys for x in g.gaps), "节点或连线关联资料缺口，请保留其核实目标。")


def step_edit(g, s, src, dst):
    key = src.key
    require(key != s.start_step, "请保留场景入口。")
    edges = rows(g, s, "transitions")
    incoming = [e for e in edges if e.to_step == key]
    outgoing = [e for e in edges if e.from_step == key]
    attached = [e for e in g.effects if e.step_key == key]
    impacts = [i for i in rows(g, s, "impacts") if i.source_step_key == key]
    drop = []
    if dst:
        require(
            src.module_key == dst.module_key
            and src.label == dst.label
            and branch_text(src.action) == branch_text(dst.action),
            "仅合并同模块、同名称且操作一致的步骤。",
        )
        for item in src.knowledge:
            if item not in dst.knowledge:
                dst.knowledge.append(item)
        for e in attached:
            e.step_key = dst.key
        for i in impacts:
            i.source_step_key = dst.key
        for e in incoming + outgoing:
            if e.from_step == key:
                e.from_step = dst.key
            if e.to_step == key:
                e.to_step = dst.key
            if e.from_step == e.to_step:
                require(e.kind == "next", "不能丢弃分支或回查条件。")
                drop.append(e.key)
                dst.evidence_keys = unique(dst.evidence_keys + e.evidence_keys)
    else:
        require(not attached and not impacts, "请先处理该步骤的数据变化和下游影响。")
        if not outgoing and key not in s.main_path:
            drop = [e.key for e in incoming]
        else:
            require(
                len(incoming) == len(outgoing) == 1 and incoming[0].kind == outgoing[0].kind == "next",
                "分叉、汇合或主线终点无法安全跳过。",
            )
            first, last = incoming[0], outgoing[0]
            require(
                (first.condition, first.outcome) == (last.condition, last.outcome),
                "前后连线条件或结果不同，无法自动衔接。",
            )
            first.to_step = last.to_step
            first.evidence_keys = unique(first.evidence_keys + last.evidence_keys)
            drop = [last.key]
    if dst:
        # Coalesce identical parallel branches, never distinct conditions.
        seen = {}
        for edge in edges:
            if edge.key in drop or dst.key not in (edge.from_step, edge.to_step):
                continue
            match = (edge.from_step, edge.to_step, edge.kind, branch_text(edge.condition), edge.outcome)
            if match in seen:
                prior = seen[match]
                prior.evidence_keys = unique(prior.evidence_keys + edge.evidence_keys)
                drop.append(edge.key)
            else:
                seen[match] = edge
    protect(g, drop)
    s.transition_keys = [k for k in s.transition_keys if k not in drop]
    s.step_keys.remove(key)
    if not any(x.module_key == src.module_key for x in rows(g, s, "steps")):
        protect(g, {src.module_key})
    if not dst:
        require(
            not any(
                e.from_step not in s.terminal_steps
                and not any(x.from_step == e.from_step for x in rows(g, s, "transitions"))
                for e in incoming
            ),
            "删除将产生没有去向的非终点。",
        )
    for field in ("main_path", "terminal_steps"):
        setattr(s, field, unique(dst.key if k == key else k for k in getattr(s, field) if k != key or dst))
    try:
        g._validate_scenario(s, {x.key: x for x in g.steps}, {x.key: x for x in g.transitions})
    except ValueError as exc:
        raise DomainError("VKS_STATE_CONFLICT", "操作会破坏流程连通性或主线。", 409) from exc


def alter(g, s, kind, src, dst):
    require(src and src != dst, "节点已变化，请刷新。")
    protect(g, {src.key})
    letters = g.lettering.get(s.key, {})
    prefix = {"effects": "#", "impacts": "!"}.get(kind, "")
    if dst:
        manual = letters.get(prefix + src.key)
        require(not manual or manual == letters.get(prefix + dst.key), "请保留有人工微调的节点，冲突文字需先核对。")
        dst.evidence_keys = unique(dst.evidence_keys + src.evidence_keys)
    if kind == "steps":
        step_edit(g, s, src, dst)
    elif kind == "effects":
        if dst:
            require(
                (src.step_key, src.object_key, src.operation, src.field)
                == (dst.step_key, dst.object_key, dst.operation, dst.field),
                "数据变化的步骤、对象、操作和字段必须相同。",
            )
            for field in ("condition", "timing", "before", "after"):
                a, b = (getattr(x, field) for x in (src, dst))
                if effect_value(a, field):
                    require(not effect_value(b, field) or a == b, "数据变化的条件、时点或状态不一致。")
                    setattr(dst, field, a)
        for i in rows(g, s, "impacts"):
            if src.key in i.source_effect_keys:
                require(dst, "仍有下游依赖，请合并到兼容节点。")
                i.source_effect_keys = unique(dst.key if k == src.key else k for k in i.source_effect_keys)
        g.effects.remove(src)
        if not any(e.object_key == src.object_key and e.step_key in s.step_keys for e in g.effects):
            protect(g, {src.object_key})
    elif kind == "impacts":
        if dst:
            skip = {"key", "source_effect_keys", "evidence_keys", "label"}
            require(src.model_dump(exclude=skip) == dst.model_dump(exclude=skip), "下游目标、条件或依据不同。")
            dst.source_effect_keys = unique(dst.source_effect_keys + src.source_effect_keys)
            require(len(dst.source_effect_keys) <= 8, "合并后的来源超过限制。")
        g.impacts.remove(src)
    else:
        require(dst and stamp(src) == stamp(dst), "仅合并完全相同的连线。")
        s.transition_keys.remove(src.key)


def scope(g, s, kind, src):
    # New context for a reused key must not inherit an unrelated deletion.
    prefix = {"effects": "#", "impacts": "!"}.get(kind, "")
    label = g.lettering.get(s.key, {}).get(prefix + src.key)
    context = [s.applicability, label.model_dump() if label else None]
    if kind == "steps":
        context += sorted(
            (e.kind, e.condition, e.outcome, e.from_step == src.key)
            for e in rows(g, s, "transitions")
            if src.key in (e.from_step, e.to_step)
        )
    if kind == "effects":
        context.append(next(o.label for o in g.data_objects if o.key == src.object_key))
    return digest(context)


def replay(graph, scene, rules, *, visible=None):
    current = graph
    applied = set()
    for rule in rules:
        g = current.model_copy(deep=True)
        s = next(x for x in g.scenarios if x.key == scene)
        items = rows(g, s, rule["kind"])
        src, dst = (locate(items, rule[k]) for k in ("src", "dst"))
        if not src or (rule["dst"] and not dst):
            continue
        if visible is not None:
            affected = [src, *([dst] if dst else [])]
            if rule["kind"] == "steps":
                affected.extend(rows(g, s, "transitions"))
                affected.extend(rows(g, s, "effects"))
                affected.extend(rows(g, s, "impacts"))
            if not all(set(item.evidence_keys) <= visible for item in affected):
                continue
        if rule.get("scope") and rule["scope"] != scope(g, s, rule["kind"], src):
            continue
        try:
            alter(g, s, rule["kind"], src, dst)
        except DomainError:
            continue
        current = g
        applied.add(rule["id"])
    return current, applied


def governed(service, pid, projection, scene):
    g = projection.graph
    rules = read(path(service, pid, g.graph_key, scene.key)).get("rules", [])
    if not rules:
        return projection, scene
    result, _ = replay(g, scene.key, rules, visible=projection.evidence.keys())
    return type(projection)(result, projection.evidence), result.shown(
        next(s for s in result.scenarios if s.key == scene.key)
    )


def name(g, s, kind, x):
    if kind == "effects":
        label = next(o.label for o in g.data_objects if o.key == x.object_key)
        return f"{label} · {x.condition} · {x.timing}"
    return getattr(x, "label", x.key)


def manage(authoring, actor, pid, key, form):
    with _lock:
        ctx = authoring.read(actor, pid, key, form.release_id)
        require(
            ctx.graph and ctx.graph_version == form.base_graph_version and not ctx.write_conflict,
            "图谱版本已改变，请刷新。",
        )
        require(not ctx.pending_evidence, "请先核对过期引用。")
        require(any(s.key == form.scene for s in ctx.graph.scenarios), "场景不存在。")
        file = path(authoring.generator.service, pid, key, form.scene)
        rules = read(file).get("rules", [])
        version = digest(rules)
        current, active = replay(ctx.graph.model_copy(deep=True), form.scene, rules)
        s = next(x for x in current.scenarios if x.key == form.scene)
        items = rows(current, s, form.kind)
        src = next((x for x in items if x.key == form.target), None)
        if form.action == "list":
            choices = []
            if src:
                for x in items:
                    if x == src:
                        continue
                    test = current.model_copy(deep=True)
                    scene = next(z for z in test.scenarios if z.key == s.key)
                    by = {r.key: r for r in rows(test, scene, form.kind)}
                    try:
                        alter(test, scene, form.kind, by[src.key], by[x.key])
                    except DomainError:
                        continue
                    choices.append(dict(key=x.key, label=name(current, s, form.kind, x), refs=len(x.evidence_keys)))
            return dict(
                version=version,
                choices=choices,
                history=[
                    dict(
                        id=r["id"],
                        key=r["src"][0],
                        keep=r["dst"] and r["dst"][0],
                        active=r["id"] in active,
                        label=next(
                            (
                                name(ctx.graph, s, r["kind"], x)
                                for x in rows(ctx.graph, s, r["kind"])
                                if x.key == r["src"][0]
                            ),
                            "原节点已变化",
                        ),
                    )
                    for r in rules
                ],
            )
        require(form.version == version, "节点已变化，请重新打开。")
        if form.action == "restore":
            updated = [r for r in rules if r["id"] != form.rule_id]
            require(len(updated) < len(rules), "找不到恢复记录。")
            _, after = replay(ctx.graph, s.key, updated)
            require(after == active - {form.rule_id}, "请先恢复依赖此操作的记录。")
        else:
            dst = next((x for x in items if x.key == form.keep), None)
            require(src and (not form.keep or dst), "请选择有效节点。")
            rule = dict(kind=form.kind, src=[src.key, stamp(src)], dst=[dst.key, stamp(dst)] if dst else None)
            rule["scope"] = scope(current, s, form.kind, src)
            rule["id"] = digest(rule)
            alter(current, s, form.kind, src, dst)
            if form.action == "preview":
                return dict(refs=len((dst or src).evidence_keys), steps=len(s.step_keys), edges=len(s.transition_keys))
            updated = rules + [rule]
            _, after = replay(ctx.graph, s.key, updated)
            require(after == active | {rule["id"]} and len(after) == len(active) + 1, "操作与已有规则冲突。")
        save(file, dict(rules=updated))
        return dict(version=digest(updated))
