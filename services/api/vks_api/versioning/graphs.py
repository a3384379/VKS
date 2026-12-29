"""Adopt exact legacy business graph files into versioned storage."""

import re
from collections import defaultdict
from itertools import chain
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import defer

from ..business_graph_generation import (
    LegacyGeneratedGraphArchive,
    LegacyGraphArchive,
    active_graph_revisions_path,
    load_active_graph_revisions,
    load_generated_graph,
)
from ..business_graphs import (
    MAX_GRAPH_ARCHIVE_BYTES,
    BusinessGraphService,
    add_impact_sidecar,
    load_impact_sidecar,
    load_saved_graph,
)
from ..materials import MaterialTrash
from ..models import Release
from ..portable_embed_scope import normal_release
from ..reading import ReadingService, chunks
from ..service import DomainError, canonical, sha
from .models import GraphSelection

GRAPH_KEY = re.compile(r"[a-z][a-z0-9_-]{0,95}")
GRAPH_WORKSPACE = "graph_workspace"


def legacy_graph_keys(directory, release):
    legacy = load_saved_graph(directory, release.project_id, release)
    index = load_active_graph_revisions(directory, release.id)
    keys = {legacy.graph_key} if legacy else set()
    if index and (str(index.project_id), str(index.release_id), index.manifest_sha256) == (
        release.project_id, release.id, release.manifest_sha256,
    ):
        keys.update(index.revisions)
    for group in ("generated", "releases"):
        keys.update(
            path.stem for path in (directory / group / release.id).glob("*.json")
            if GRAPH_KEY.fullmatch(path.stem)
        )
    return keys


def legacy_graph_record(service, session, directory, release, graph_key):
    pid = release.project_id
    generated = load_generated_graph(directory, pid, release, graph_key, session=session, objects=service.objects)
    saved = load_saved_graph(directory, pid, release, graph_key)
    graph = generated.graph if generated else saved
    if graph is None:
        return None
    if not generated or generated.origin == "generated":
        impacts = load_impact_sidecar(directory, pid, release, graph_key)
        graph = add_impact_sidecar(graph, impacts)
    if generated and generated.origin == "generated":
        record = LegacyGeneratedGraphArchive.model_validate({
            **generated.model_dump(),
            "graph": graph,
            "fallback_graph": add_impact_sidecar(saved, impacts) if saved else None,
            "origin": "legacy_generated",
        })
    elif generated:
        record = generated
    else:
        digest = sha(canonical(graph.model_dump(mode="json")))
        record = LegacyGraphArchive(
            preview_id=uuid5(NAMESPACE_URL, "urn:vks:legacy-graph:" + digest), graph=graph, origin="legacy",
        )
    return record


def archive_legacy_graphs(service, session, release, *, keys=None, directory=None, persist=True):
    """Archive graphs anchored to one verified legacy release without changing its manifest."""
    if release.storage_format != "legacy_manifest":
        return {}
    directory = BusinessGraphService(service).directory if directory is None else Path(directory)
    pid = release.project_id
    stored = {
        row.graph_key: row for row in session.scalars(
            select(GraphSelection).where(GraphSelection.project_id == pid, GraphSelection.release_id == release.id)
        ) if keys is None or row.graph_key in keys
    }
    candidates = legacy_graph_keys(directory, release) - stored.keys()
    if keys is not None:
        candidates &= keys
    if not candidates:
        return stored
    ReadingService(service).index(session, release)
    for graph_key in sorted(candidates):
        record = legacy_graph_record(service, session, directory, release, graph_key)
        if record is None:
            continue
        raw = record.model_dump_json().encode("utf-8")
        if len(raw) > MAX_GRAPH_ARCHIVE_BYTES:
            raise DomainError("VKS_LIMIT_EXCEEDED", "旧图谱与影响关系归档超过保存上限", 413)
        row = GraphSelection(
            project_id=pid, release_id=release.id, graph_key=graph_key,
            revision_id=str(record.preview_id), payload_hash=service.objects.put(session, raw).hash,
        )
        if persist:
            session.add(row)
        stored[graph_key] = row
    return stored


def archive_workspace_graphs(service, session, pid):
    directory = BusinessGraphService(service).directory
    release_ids = set()
    candidates = chain(directory.glob("*.json"), (directory / "generated").glob("*"), (directory / "releases").glob("*"))
    for path in candidates:
        identity = path.stem if path.parent == directory else path.name
        try:
            if identity == str(UUID(identity)):
                release_ids.add(identity)
        except ValueError:
            continue
    changed = False
    for group in chunks(release_ids):
        trashed = select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
        )
        for release in session.scalars(select(Release).where(
            Release.project_id == pid, Release.id.in_(group), normal_release(), Release.id.not_in(trashed),
        )):
            try:
                records = archive_legacy_graphs(service, session, release, directory=directory)
                changed |= any(row in session.new for row in records.values())
            except DomainError as error:
                if error.code != "VKS_INTEGRITY_ERROR":
                    raise
    return changed


def pin_workspace_export_graphs(service, s, pid):
    """Copy the current registry's eligible legacy graphs into an export-only root."""
    from .state_tree import StateTree

    graphs = BusinessGraphService(service)
    registry = graphs._registry(pid)
    if not registry:
        return None
    trashed = select(MaterialTrash.target_id).where(
        MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
    )
    releases = {
        row.id: row for row in s.scalars(select(Release).where(
            Release.project_id == pid, Release.storage_format == "legacy_manifest",
            normal_release(), Release.id.not_in(trashed),
        ).order_by(Release.created_at.desc(), Release.id.desc()))
    }
    indexes = {rid: load_active_graph_revisions(graphs.directory, rid, session=s) for rid in releases}
    plans, by_release = [], defaultdict(set)
    for registration in registry:
        key = registration.graph_key
        for rid in graphs._linked_release_ids(list(releases), registration, indexes=indexes):
            plans.append((rid, key))
            by_release[rid].add(key)
    records = {}
    for rid, keys in by_release.items():
        try:
            records[rid] = archive_legacy_graphs(
                service, s, releases[rid], keys=keys, directory=graphs.directory, persist=False,
            )
        except DomainError as exc:
            if exc.code != "VKS_INTEGRITY_ERROR":
                raise
    pinned = [
        {"release_id": rid, "graph_key": key, "revision_id": row.revision_id, "payload_hash": row.payload_hash}
        for rid, key in plans if (row := records.get(rid, {}).get(key)) is not None
    ]
    if pinned:
        return StateTree(service.objects, s).put_record(pinned, dependencies=[row["payload_hash"] for row in pinned])
    return None


def load_linked_graphs(service, s, pid, source):
    from ..business_graph_generation import read_graph_object
    from .state_tree import StateTree

    root = source.get("linked_graphs_root")
    if not root:
        return {}
    graphs = {}
    for row in StateTree(service.objects, s).record(root):
        rid, key = row["release_id"], row["graph_key"]
        release = s.get(Release, rid)
        if release is None or release.project_id != pid:
            raise DomainError("VKS_OBJECT_CORRUPT", "图谱来源与固定版本范围不一致", 409)
        if any(s.get(MaterialTrash, (pid, kind, rid)) for kind in ("version", "purged_version")):
            continue
        graphs[rid, key] = read_graph_object(
            service.objects, s, release, key, row["revision_id"], row["payload_hash"],
        )
    return graphs


def graph_workspace(tree, pid, root):
    return bool(root and tree.find(pid, root, "workspace", GRAPH_WORKSPACE))


def graph_origin(graphs, s, actor, pid, rid, *, by_entity=False):
    """Load an exact origin, including a named state-root version."""
    analysis, release = graphs.reading.baseline(s, actor, pid, release_id=rid, graph=True)
    if by_entity and analysis and getattr(release, "graph_read", False):
        return analysis, release, release.origin_selections
    choices, _ = graphs.reading.selections(s, analysis, release)
    return analysis, release, choices


def graph_revision(service, s, pid, record, *, catalog_row=None, outline=None, collect_outline=False):
    from ..business_graph_generation import read_graph_object

    origin = s.get(Release, record["release_id"], options=(defer(Release.manifest_json),))
    if origin is None or origin.project_id != pid or record["project_id"] != pid:
        raise DomainError("VKS_OBJECT_CORRUPT", "图谱来源与固定版本范围不一致", 409)
    facts = s.info.get("vks_graph_read_facts")
    if outline is not None:
        from ..graph_progress_outline import read_outline

        if summary := read_outline(service.objects, origin, record, catalog_row, outline):
            return summary
    archive = read_graph_object(
        service.objects, s, origin, record["graph_key"], record["revision_id"], record["payload_hash"],
        catalog_row=catalog_row,
    )
    if collect_outline and facts and catalog_row is not None:
        from ..graph_progress_outline import encode_outline

        if entry := encode_outline(archive, catalog_row):
            facts.new_outlines[catalog_row.hash] = entry
    return archive


def graph_read_root(s, pid, release_id, aid):
    from ..materials import StudioWorkspace
    from .models import ProjectCommit, ProjectHead

    if release_id:
        release = s.get(Release, release_id)
        return release.root_hash if release and release.project_id == pid else None
    if aid and s.info.get("vks_read_only"):
        cache = s.info.setdefault("vks_workspace_graph_roots", {})
        if (pid, aid) not in cache:
            rows = s.execute(select(StudioWorkspace, ProjectHead, ProjectCommit)
                             .join(ProjectHead, ProjectHead.project_id == StudioWorkspace.project_id)
                             .join(ProjectCommit, ProjectCommit.id == ProjectHead.head_commit_id)
                             .where(StudioWorkspace.project_id == pid, StudioWorkspace.analysis_set_id == aid,
                                    ProjectCommit.project_id == pid)).first()
            cache[pid, aid] = rows[2].root_hash if rows else None
        return cache[pid, aid]
    workspace = s.get(StudioWorkspace, pid) if aid else None
    head = s.get(ProjectHead, pid) if workspace and workspace.analysis_set_id == aid else None
    commit = s.get(ProjectCommit, head.head_commit_id) if head else None
    return commit.root_hash if commit else None


def graph_selection_record(pid, proposal, payload_hash):
    graph = proposal.graph
    return {
        "project_id": pid, "release_id": str(graph.release_id), "graph_key": graph.graph_key,
        "revision_id": str(proposal.preview_id), "payload_hash": payload_hash, "title": graph.title,
    }


def graph_selection_dependencies(record, origin):
    references = [record["payload_hash"]]
    if record.get("evolution_hash"):
        references.append(record["evolution_hash"])
    if record.get("previous_graph_ref"):
        references.append(record["previous_graph_ref"])
    references.extend(record.get("history_graph_refs", ()))
    if origin.root_hash:
        references.append(origin.root_hash)
    return references


def put_graph_selection(tree, record, origin):
    return tree.put_record(record, dependencies=graph_selection_dependencies(record, origin))


def adoption_candidates(service, s, actor, pid, aid):
    from ..business_graph_overview import gap_overview

    graphs = BusinessGraphService(service)
    overview = gap_overview(graphs, actor, pid, None, aid, session=s)
    selected, skipped = {}, []
    for module in overview.modules:
        key = module.graph_key
        if not module.has_graph or not module.release_id:
            skipped.append(key)
            continue
        rid = str(module.release_id)
        origin = s.get(Release, rid)
        if any(s.get(MaterialTrash, (pid, kind, rid)) for kind in ("version", "purged_version")):
            skipped.append(key)
            continue
        existing = s.get(GraphSelection, (pid, rid, key))
        if existing:
            proposal = read_existing_graph(service, s, origin, existing)
            record = graph_selection_record(pid, proposal, existing.payload_hash)
            raw = None
        elif origin.storage_format == "legacy_manifest":
            proposal = legacy_graph_record(service, s, graphs.directory, origin, key)
            if not proposal:
                skipped.append(key)
                continue
            raw = proposal.model_dump_json().encode()
            if len(raw) > MAX_GRAPH_ARCHIVE_BYTES:
                skipped.append(key)
                continue
            record = graph_selection_record(pid, proposal, sha(raw))
        else:
            skipped.append(key)
            continue
        record["menu"] = module.menu.model_dump(mode="json")
        record["gap_statuses"] = {gap.key: gap.status for gap in module.gaps}
        selected[key] = record, raw, proposal
    return selected, skipped


def read_existing_graph(service, s, origin, row):
    from ..business_graph_generation import read_graph_object

    return read_graph_object(service.objects, s, origin, row.graph_key, row.revision_id, row.payload_hash)


def can_initialize_empty_graph_workspace(graphs, s, pid):
    """An empty marker may only be created when there are no old graphs to hide."""
    trashed = select(MaterialTrash.target_id).where(
        MaterialTrash.project_id == pid, MaterialTrash.kind.in_(("version", "purged_version")),
    )
    releases = list(s.scalars(select(Release).where(
        Release.project_id == pid, normal_release(), Release.id.not_in(trashed),
    )))
    return not s.scalar(select(GraphSelection.graph_key).where(
        GraphSelection.project_id == pid, GraphSelection.release_id.not_in(trashed),
    ).limit(1)) and not any(
        (graphs.directory / f"{release.id}.json").exists()
        or active_graph_revisions_path(graphs.directory, release.id).exists()
        or legacy_graph_keys(graphs.directory, release)
        for release in releases
    )


def adopt_graph_workspace(versions, actor, pid, *, fingerprint=None, key=None):
    from .commits import locked_head, publish, working_analysis
    from .state_tree import StateTree
    from .storage import write_fence

    service = versions.service
    write = fingerprint is not None
    with service.db() if write else versions.reading.db() as s:
        versions._authorize(s, actor, pid, "knowledge:edit")
        from .models import ProjectCommit, ProjectHead

        head = locked_head(s, pid) if write else s.get(ProjectHead, pid)
        if head is None:
            raise DomainError("VKS_INVALID_SCOPE", "请先建立当前工作区版本", 409)
        if write:
            write_fence(s)
        analysis = working_analysis(s, pid)
        if not analysis:
            raise DomainError("VKS_INVALID_SCOPE", "项目没有可编辑工作区", 409)
        tree = StateTree(service.objects, s)

        def plan():
            root = s.get(ProjectCommit, head.head_commit_id).root_hash
            if graph_workspace(tree, pid, root):
                raise DomainError("VKS_STATE_CONFLICT", "当前工作区已启用版本化图谱", 409)
            records, skipped = adoption_candidates(service, s, actor, pid, analysis.id)
            empty = not records and can_initialize_empty_graph_workspace(BusinessGraphService(service), s, pid)
            values = [head.head_commit_id, [v[0] for _, v in sorted(records.items())], sorted(skipped)]
            if not records:
                values.append(empty)
            digest = sha(canonical(values))
            return records, skipped, digest, empty

        def apply():
            records, skipped, digest, empty = plan()
            if digest != fingerprint:
                raise DomainError("VKS_VERSION_CONFLICT", "图谱或工作区已变化，请重新预检", 409)
            if not records and not empty:
                raise DomainError("VKS_STATE_CONFLICT", "请先核对现有图谱，再接入版本管理", 409)
            current = s.get(ProjectCommit, head.head_commit_id)
            pointers = dict.fromkeys(identity for identity, _ in tree.items(pid, current.root_hash, "graphs"))
            from ..graph_progress_outline import record_published

            with tree.batch():
                for graph, (record, raw, proposal) in records.items():
                    if raw is not None:
                        service.objects.put(s, raw)
                        s.add(GraphSelection(**{name: value for name, value in record.items()
                                                if name not in {"menu", "gap_statuses", "title"}}))
                    from ..business_graph_generation import track_gaps

                    record["gap_ids"] = track_gaps(proposal.graph, proposal.graph, {})
                    record_published(s, record["payload_hash"], proposal)
                    pointers[graph] = put_graph_selection(tree, record, s.get(Release, record["release_id"]))
                marker = tree.put_record({"version": 1})
            receipt = publish(
                s, service.objects, actor.id, analysis, {"graphs": pointers, "workspace": {GRAPH_WORKSPACE: marker}},
                expected=head.workspace_generation, kind="graph.adopt", tree=tree,
            )
            s.info.setdefault("v5_captured_projects", set()).add(pid)
            service.audit(s, actor, pid, "graph.adopt", receipt["commit_id"])
            return {**receipt, "adopted": len(records), "skipped": skipped}

        if write:
            return service.idem(s, actor, pid, "graph.adopt", key, {"fingerprint": fingerprint}, apply)
        records, skipped, digest, empty = plan()
        return {
            "fingerprint": digest, "eligible": len(records), "eligible_graph_keys": sorted(records),
            "skipped": skipped, "empty_workspace": empty,
        }


def update_graph_workspace(service, s, pid, actor_id, proposals, *, kind="graph.update", operation_id=None,
                           review_entries=None, judged_keys=(), review_policy=None):
    from .commits import locked_head, publish, working_analysis
    from .models import ProjectCommit
    from .state_tree import StateTree

    head = locked_head(s, pid)
    if not head:
        return
    tree = StateTree(service.objects, s)
    root = s.get(ProjectCommit, head.head_commit_id).root_hash
    if not graph_workspace(tree, pid, root):
        return
    analysis = working_analysis(s, pid)
    if not analysis:
        raise DomainError("VKS_INVALID_SCOPE", "项目没有可编辑工作区", 409)
    records = {}
    for record in proposals:
        origin = s.get(Release, record["release_id"])
        records[record["graph_key"]] = put_graph_selection(tree, record, origin)
    updates = {"graphs": records}
    if review_entries or judged_keys:
        from ..assessment_inheritance import update_index
        from ..graph_review_authority import record_origins

        origins = None
        if judged_keys:
            source, = proposals
            origins = record_origins(s, pid, analysis.id, source, judged_keys, head.workspace_generation + 1, review_policy)
        update_index(tree, pid, root, updates, review_entries or {}, origins=origins)
    receipt = publish(
        s, service.objects, actor_id, analysis, updates,
        expected=head.workspace_generation, kind=kind, operation_id=operation_id, tree=tree,
    )
    if kind == "graph.review.restore":
        from ..assessment_inheritance import review_index

        # Verify the actual new root, never a cached before-image. An assertion
        # or a check after commit would leave a broken workspace on mismatch.
        fresh = StateTree(service.objects, s)
        after = receipt["root_hash"]
        if (receipt["no_op"] or any(fresh.find(pid, after, "graphs", k) != ref for k, ref in records.items())
                or any(review_index(fresh, pid, after).get(k) != entry for k, entry in (review_entries or {}).items())):
            raise DomainError("VKS_OBJECT_CORRUPT", "历史核实写入回读不一致，已取消本次恢复", 409)
    s.info.setdefault("v5_captured_projects", set()).add(pid)
    return receipt


def review_graph_gap_statuses(service, s, actor, pid, aid):
    from ..business_graph_overview import gap_overview
    from ..graph_read_facts import read_facts
    from ..reading import review_policy_scope

    # Checklist labels and the expanded response are presentation only.
    # Keep every authorization, supplement, proof and historical receipt check.
    reasons, citations, mappings = {}, {}, {}
    with review_policy_scope(s), read_facts(s, pid, actor=actor, aid=aid):
        overview = gap_overview(
            BusinessGraphService(service), actor, pid, None, aid, session=s,
            invalidation_sink=reasons, citation_sink=citations, assessment_sink=mappings,
            include_checklist=False, expand_evidence=False,
        )
    return overview, reasons, citations, mappings


def capture_graph_gap_statuses(service, s, actor, pid, analysis, head, *, review=None):
    from .commits import publish
    from .models import ProjectCommit
    from .state_tree import StateTree

    tree = StateTree(service.objects, s)
    root = s.get(ProjectCommit, head.head_commit_id).root_hash
    if not graph_workspace(tree, pid, root):
        return
    from ..assessment_inheritance import review_index, review_pins, update_index

    index = review_index(tree, pid, root)
    entries = {}
    overview, reasons, citations, mappings = review or review_graph_gap_statuses(service, s, actor, pid, analysis.id)
    changes = {}
    for module in overview.modules:
        ref = tree.find(pid, root, "graphs", module.graph_key)
        if not ref or not module.has_graph:
            continue
        record = tree.record(ref)
        # Never replace an unobserved question with a low-privilege projection.
        statuses = dict(record.get("gap_statuses", {}))
        invalidations = dict(record.get("gap_invalidations", {}))
        pins = dict(review_pins(index, record).get("assessment_pins", {}))
        aligned = citations.get(module.graph_key, {})
        for gap in module.gaps:
            if "source_unproven" in gap.recovery_checks:
                continue
            state = gap.assessment_state
            if state and state.assessment_id:
                rid = str(state.assessment_id)
                pins[gap.key] = {"assessment_id": rid, "validity": state.validity, "mapped_revisions": mappings[rid]}
                if "review_inputs_expanded" in state.stale_reasons:
                    pins[gap.key].update(expanded_inputs=True, validity="stale")
                if "history_only" in state.stale_reasons:
                    pins[gap.key].update(history_only=True, validity="stale")
                if state.stale_reasons:
                    pins[gap.key]["stale_reasons"] = state.stale_reasons
            elif gap.key in record.get("gap_judgments", {}):
                pins.pop(gap.key, None)
        for gap in module.gaps:
            if "source_unproven" in gap.recovery_checks or (
                gap.status == "未补资料" and gap.key in record.get("gap_judgments", {})
            ):
                continue
            statuses[gap.key] = gap.status
            invalidations.pop(gap.key, None)
            if gap.key in reasons:
                invalidations[gap.key] = reasons[gap.key]
        entries[module.graph_key] = {
            "revision_id": record["revision_id"], "assessment_pins": pins, "citation_pins": aligned,
        }
        if statuses != record.get("gap_statuses", {}) or invalidations != record.get("gap_invalidations", {}):
            if invalidations:
                record["gap_invalidations"] = invalidations
            else:
                record.pop("gap_invalidations", None)
            record["gap_statuses"] = statuses
            changes[module.graph_key] = put_graph_selection(tree, record, s.get(Release, record["release_id"]))
    updates = {"graphs": changes} if changes else {}
    update_index(tree, pid, root, updates, entries)
    if updates:
        publish(
            s, service.objects, actor.id, analysis, updates,
            expected=head.workspace_generation, kind="graph.gap_status", tree=tree,
        )
        s.info.setdefault("v5_captured_projects", set()).add(pid)
