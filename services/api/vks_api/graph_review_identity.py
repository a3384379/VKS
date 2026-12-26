"""Resolve old question identities once from a complete immutable graph."""

from .service import DomainError


def review_selection(service, session, pid, record):
    from .business_graph_generation import track_gaps
    from .versioning.graphs import graph_revision

    graph = graph_revision(service, session, pid, record).graph
    identities = track_gaps(graph, graph, record)
    stored = record.get("gap_ids", {})
    if (not all(identities.values()) or len(set(identities.values())) != len(identities)
            or any(not identity or identities.get(key) != identity for key, identity in stored.items())):
        raise DomainError("VKS_STATE_CONFLICT", "图谱问题身份不唯一，禁止自动复核", 409)
    if stored == identities:
        return record
    # Never infer continuity for a tracked question whose stored identity disappeared.
    if record.get("previous_graph_ref"):
        from .versioning.state_tree import StateTree

        previous = StateTree.for_read(service.objects, session).record(record["previous_graph_ref"])
        if previous.get("project_id") != pid or previous.get("graph_key") != record["graph_key"]:
            raise DomainError("VKS_STATE_CONFLICT", "图谱来源不一致", 409)
        for key in identities.keys() - stored.keys():
            prior = previous.get("gap_ids", {}).get(key)
            if prior and prior != identities[key]:
                raise DomainError("VKS_STATE_CONFLICT", "历史问题身份无法确认", 409)
    return dict(record, gap_ids=identities)
