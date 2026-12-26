"""The business facts and citations needed to evaluate a graph question."""

from collections import defaultdict

from .business_graph_generation import review_targets, target_context


class ReviewContext:
    """Index only incident conditional paths. Do not pull in unrelated scenarios."""

    def __init__(self, graph):
        self.graph = graph
        self.targets = review_targets(graph)
        self.paths = defaultdict(list)
        for edge in graph.transitions:
            if edge.kind == "conditional":
                for key in {edge.key, edge.from_step, edge.to_step}:
                    self.paths[key].append(edge)
        for row in (*graph.effects, *graph.impacts):
            self.paths[row.key] = self.paths[getattr(row, "step_key", None) or row.source_step_key]
        self.scopes = defaultdict(list)
        for scene in graph.scenarios:
            for key in scene.transition_keys:
                self.scopes[key].append(scene)
            self.paths[scene.key] = [edge for key in scene.transition_keys for edge in self.paths[key]]

    def scope(self, gap):
        target = self.targets.get(gap.target_key)
        keys = dict.fromkeys(gap.evidence_keys)

        def include(row):
            refs = self.graph.evidence_keys if isinstance(row, tuple) else getattr(row, "evidence_keys", ())
            keys.update(dict.fromkeys(refs))
            return target_context(self.graph, row)

        context = include(target)
        paths = []
        for edge in self.paths.get(gap.target_key, ()):
            paths.append(
                {
                    "scenarios": [
                        {k: v for k, v in include(scene).items() if k in ("label", "applicability")}
                        for scene in self.scopes[edge.key]
                    ],
                    "source": include(self.targets[edge.from_step]),
                    "transition": include(edge),
                    "destination": include(self.targets[edge.to_step]),
                }
            )
        if paths:
            context["paths"] = paths
        return context, tuple(keys)


def inheritance_view(before, after):
    """Compare business assertions separately from appended measurement records.

    Never use this projection for reading, authorization, model input or storage.
    Only a new reference on an otherwise identical step can be discounted.
    """
    import re

    from .graph_gap_rules import find_conflict
    from .graph_proofs import contradictory

    prior = {step.key: step for step in before.steps}
    existing = {ref.key for ref in before.evidence}
    added = {ref.key: ref.claim for ref in after.evidence if ref.key not in existing}

    def observation(text):
        # Closed set of recorded field values. Free prose, obligations, limits
        # and statements about applicability still require a fresh judgment.
        # A generic default, deadline or policy is not a recorded sample.
        if not re.search(r"\d{3,}|日志|实测|采集|观测|样本|实录", re.sub(r"\d+:\d+(?::\d+)?", "", text)):
            return False
        parts = re.split(r"[,，;；。\n]", text.strip(" -。\n"))
        return bool(parts) and all(re.fullmatch(
            r"[^。！？?!:：=<>]{1,90}?(?:时间|日期|创建|记录|采集|观测|测得|耗时|数量|金额)"
            r"\s*(?:为|是|于|却是|[:：=])?\s*(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}\s*)?"
            r"(?:\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:毫秒|秒|元|笔|条|次))",
            part.strip(),
        ) and not re.search(r"不|未|禁止|允许|必须|需要|应当|限制|上限|下限|最多|至少|仅|如果|条件|权限|失败|例外|取消|改为|重复|"
                           r"默认|截止|有效期|固定|最迟|最早|生效|失效|规则|策略|可以|不得|应为|超过|低于|之前|之后", part)
            for part in parts)

    def compare(step):
        old = prior.get(step.key)
        if not old or old == step:
            return step
        extra = set(step.evidence_keys) - set(old.evidence_keys)
        if not extra or not extra <= added.keys() or not all(observation(added[k]) for k in extra):
            return step
        notes = [entry for entry in step.knowledge if entry.evidence_key in extra]
        if any(entry.kind not in {"rule", "input", "output"} or entry.text != added[entry.evidence_key]
               or (entry.condition and not entry.text.lstrip("- ").startswith(entry.condition)) for entry in notes):
            return step
        stripped = step.model_copy(update={
            "knowledge": [entry for entry in step.knowledge if entry.evidence_key not in extra],
            "evidence_keys": [key for key in step.evidence_keys if key not in extra],
        })
        if stripped != old:
            return step
        claims = [added[k] for k in extra]
        prior_text = [old.action, *(entry.text for entry in old.knowledge)]
        if contradictory(prior_text + claims) or find_conflict(prior_text, claims):
            return step
        return old

    if not added or not hasattr(after, "model_copy"):
        return after
    # Never ignore measurements when the question asks about a measurement
    # or event ordering, even on an incident path.
    from .graph_answer_coverage import requirements

    protected = set()
    paths = ReviewContext(before)
    for gap in before.gaps:
        if re.search(r"日期|哪[天日年月]|几[年月日号点]|年月日|时间|时刻|先后|顺序|何时|时长|耗时|早于|晚于|间隔|金额|数量|次数", gap.question) or any(
            req.kind in {"measure", "timing"} for req in requirements(gap.question)
        ):
            protected.add(gap.target_key)
            for edge in paths.paths.get(gap.target_key, ()):
                protected.update((edge.from_step, edge.to_step))
    steps = [step if step.key in protected else compare(step) for step in after.steps]
    if steps == after.steps:
        return after
    return after.model_copy(update={"steps": steps})


def inherited_observations(graph, gap, context, extra, evidence):
    """Reapply the writer's observation checks to the stored decision's input boundary.

    Only fully visible, attached step measurements can be left out of an earlier
    decision. Keep the actual graph for permission, proof and contradiction checks.
    """
    from .graph_review_policy import annotations

    if not extra:
        return True
    attached = {entry.get("evidence_key") for entry in annotations(context)}
    if not extra <= attached or not extra <= evidence.keys():
        return False
    for ref in graph.evidence:
        if ref.key in extra and (ref.claim != evidence[ref.key].claim
                                 or ref.section_revision_id != evidence[ref.key].section_revision_id):
            return False
    steps = []
    for step in graph.steps:
        if extra.isdisjoint(step.evidence_keys):
            steps.append(step)
            continue
        keys = [k for k in step.evidence_keys if k not in extra]
        if not keys:
            return False
        steps.append(step.model_copy(update={
            "knowledge": [entry for entry in step.knowledge if entry.evidence_key not in extra],
            "evidence_keys": keys,
        }))
    boundary = graph.model_copy(update={
        "steps": steps, "evidence": [r for r in graph.evidence if r.key not in extra],
    })
    checked = inheritance_view(boundary, graph)
    if checked is graph:
        return False
    _, inputs = ReviewContext(checked).scope(gap)
    return extra.isdisjoint(inputs)
