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
