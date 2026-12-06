"""Keep graph matching anchored to the graph selection used when a scan started."""

from types import SimpleNamespace

from .business_graph_contracts import BusinessGraphInput, GraphEvidenceInput
from .business_graph_generation import load_generated_graph
from .business_graphs import load_saved_graph
from .graph_evolution import missing, stale
from .service import DomainError
from .versioning.graphs import graph_workspace
from .versioning.models import ProjectCommit, ProjectHead, RetentionRoot
from .versioning.service import VersionService
from .versioning.state_tree import StateTree


def freeze_graph_basis(evolution, s, actor, pid, aid, run_id, requested):
    tree = StateTree(evolution.service.objects, s)
    head = s.get(ProjectHead, pid)
    commit = s.get(ProjectCommit, head.head_commit_id) if head else None
    if commit and commit.analysis_set_id == str(aid) and graph_workspace(tree, pid, commit.root_hash):
        return {"commit_id": commit.id}, requested or [key for key, _ in tree.items(pid, commit.root_hash, "graphs")]

    keys = requested or [item.graph_key for item in evolution.graphs._registry(pid)]
    snapshots = {}
    for key in keys:
        try:
            graph, origin, _ = evolution._base(s, actor, pid, aid, key)
        except DomainError as error:
            if error.status not in (403, 404, 409):
                raise
            continue
        # Keep the inputs of a selected generated graph. A readable static fallback
        # has its own evidence and must not inherit the hidden generation inputs.
        directory = evolution.graphs.directory
        archive = load_generated_graph(directory, pid, origin.release, key, session=s, objects=evolution.service.objects)
        generated_visible = archive and (
            archive.origin in ("legacy", "authored") or len(
                evolution.graphs._evidence(s, actor, pid, origin.choices, archive.inputs)
            ) == len(archive.inputs)
        )
        if generated_visible and archive.graph == graph:
            inputs = [ref.model_dump(mode="json") for ref in archive.inputs]
        else:
            fallback = archive.fallback_graph if archive and archive.origin == "legacy_generated" else (
                load_saved_graph(directory, pid, origin.release, key)
            )
            if fallback != graph:
                raise stale()
            inputs = []
        snapshots[key] = tree.put_record({
            "graph": graph.model_dump(mode="json"), "inputs": inputs,
        })
    if not snapshots:
        return {}, keys
    root = tree.put_record(snapshots, dependencies=snapshots.values())
    s.add(RetentionRoot(kind="graph_scan", owner_id=run_id, root_hash=root))
    return {"legacy_root": root}, keys


def frozen_selection(evolution, s, actor, pid, run):
    basis = run.scope.get("graph_basis")
    if basis is None:
        # Runs stored before graph bases were recorded retain their prior read behavior.
        return evolution.graphs._selected_graphs(s, actor, pid, None, run.scope["form"]["analysis_set_id"])
    if not (commit_id := basis.get("commit_id")):
        return None
    commit = VersionService(evolution.service)._commit(s, pid, commit_id)
    if commit.analysis_set_id != run.scope["form"]["analysis_set_id"]:
        raise missing()
    return StateTree(evolution.service.objects, s), commit.root_hash


def load_graph_basis(evolution, s, actor, pid, run, graph_key, selection):
    aid = run.scope["form"]["analysis_set_id"]
    basis = run.scope.get("graph_basis")
    if basis is None:
        return evolution._base(s, actor, pid, aid, graph_key)
    if selection is not None:
        return evolution._versioned_base(s, actor, pid, selection, graph_key)
    if not (root := basis.get("legacy_root")):
        raise missing()
    tree = StateTree(evolution.service.objects, s)
    if not (ref := tree.record(root).get(graph_key)):
        raise missing()
    snapshot = tree.record(ref)
    graph = BusinessGraphInput.model_validate(snapshot["graph"])
    if str(graph.project_id) != pid or graph.graph_key != graph_key:
        raise missing()
    analysis, release, choices = evolution._release(s, actor, pid, graph.release_id)
    if not evolution.graphs._menu_page(s, actor, pid, choices, graph.menu):
        raise missing()
    evolution._visible(s, actor, pid, choices,
                       [GraphEvidenceInput.model_validate(ref) for ref in snapshot["inputs"]])
    target = SimpleNamespace(analysis=analysis, release=release, choices=choices)
    evolution.authoring._validate_links(s, actor, pid, target, graph, existing=True)
    return graph, target, None
