"""Incremental index of immutable selected anchor metadata, never permissions."""

import json
from collections import OrderedDict
from threading import RLock

from pydantic import ValidationError
from sqlalchemy import select

from .immutable_facts import revision_fact
from .models import Revision
from .reading import chunks
from .service import canonical


def selected_targets(service, s, pid, choices, package_id, target, target_type, *, normalize=False):
    # setdefault gives all readers the same tiny cache lock without acquiring
    # the global write lock. Only immutable locator facts enter this cache.
    lock, projects = service.__dict__.setdefault("_interactive_target_index", (RLock(), OrderedDict()))
    selected = set(choices.values())
    signature = {k: v for k, v in target.model_dump().items() if k != "open_steps"}
    key = canonical([package_id, signature])
    with lock:
        if pid not in projects:
            projects[pid] = (set(), {}, {})
        known, raw, normal = projects[pid]
        missing = selected - known
        # Source replacement and large histories cannot retain an unbounded
        # number of superseded locators. Rebuilding changes no selected facts.
        if len(known | missing) > 100000:
            known, raw, normal = projects[pid] = (set(), {}, {})
            missing = selected
        local = {
            rid: row.metadata_json.get("interactive_anchor")
            for rid in missing
            if (row := s.identity_map.get((Revision, (rid,), None))) is not None and row.project_id == pid
        }
        facts = list(local.items())
        for batch in chunks(missing - local.keys()):
            facts.extend(
                s.execute(
                    select(Revision.id, Revision.metadata_json["interactive_anchor"].as_string()).where(
                        Revision.id.in_(batch), Revision.project_id == pid
                    )
                )
            )
        for rid, anchor in facts:
            if anchor is None:
                continue
            if isinstance(anchor, str):
                try:
                    anchor = json.loads(anchor)
                except (ValueError, TypeError):
                    continue
            if not isinstance(anchor, dict) or not isinstance(anchor.get("target"), dict):
                continue
            locator = anchor["target"]
            package = anchor.get("package_id")
            raw_key = canonical([package, {k: v for k, v in locator.items() if k != "open_steps"}])
            raw.setdefault(raw_key, set()).add(rid)
            try:
                locator = target_type.model_validate(locator).model_dump(exclude={"open_steps"})
            except ValidationError:
                continue
            normal.setdefault(canonical([package, locator]), set()).add(rid)
        known.update(missing)
        projects.move_to_end(pid)
        while len(projects) > 4:
            projects.popitem(last=False)
        return (normal if normalize else raw).get(key, set()) & selected


def package_root_ids(service, s, pid):
    from .input_versions import cached_projection
    from .models import Entity

    return cached_projection(
        service,
        s,
        ("interactive-root-identities", pid),
        lambda: prepared[1] if (prepared := s.info.get("vks_catalog_roots")) and prepared[0] == pid else tuple(
            s.scalars(
                select(Entity.id).where(
                    Entity.project_id == pid, Entity.type == "page", Entity.stable_key.startswith("material.")
                )
            )
        ),
    )


def prefetch_menu_roots(service, s, pid, selections):
    """Avoid decoding historical handbook member lists to find prototype menus."""
    from .materials import ROOT
    from .reading import ReadingService, lookup_batches

    packages = package_root_ids(service, s, pid)
    ids = {selected[eid] for selected in selections for eid in packages if selected.get(eid)}
    if not ids:
        return
    if s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite":
        known = s.info.setdefault("vks_menu_packages", {}).setdefault(pid, {})
        from sqlalchemy.orm import aliased
        from .models import Artifact, Entity

        # Select all root kinds, but hydrate only prototypes. Handbook member
        # lists are large and are never needed to authorize a menu.
        source = aliased(Revision)
        kind = source.metadata_json[ROOT]["kind"].as_string()
        for batch in lookup_batches(s, ids - known.keys()):
            query = (select(source.id, source.entity_id, kind, Revision, Entity, Artifact)
                     .select_from(source)
                     .outerjoin(Revision, (Revision.id == source.id) & (kind == "prototype"))
                     .outerjoin(Entity, Entity.id == Revision.entity_id)
                     .outerjoin(Artifact, Artifact.id == Revision.artifact_id)
                     .where(source.project_id == pid, source.id.in_(batch)))
            from .reading import prefetch_artifact_inputs

            artifacts = []
            for rid, eid, category, _, _, artifact in s.execute(query):
                known[rid] = eid, category
                if artifact:
                    artifacts.append(artifact)
            prefetch_artifact_inputs(s, pid, artifacts)
        ids = {rid for rid in ids if rid in known and known[rid][1] == "prototype"}
    ReadingService(service).revision_rows(s, ids)


def selected_roots(service, s, pid, choices, *, prototype_only=False):
    """Resolve current logical roots, reusing only their immutable revision facts."""
    from .materials import ROOT
    from .reading import ReadingService

    packages = package_root_ids(service, s, pid)
    if hasattr(choices, "prefetch"):
        choices.prefetch(packages)
    wanted = tuple((eid, choices[eid]) for eid in packages if eid in choices)
    if prototype_only and (known := s.info.get("vks_menu_packages", {}).get(pid)):
        # Keep the legacy fallback unchanged unless a real prototype root
        # exists. Unknown or mismatched rows always take the ordinary path.
        if any(known.get(rid) == (eid, "prototype") for eid, rid in wanted):
            wanted = tuple((eid, rid) for eid, rid in wanted if known.get(rid) != (eid, "documents"))
    # Commit preparation and the binding writer ask for the same roots in a
    # single transaction. Keep that exact selection even when one project has
    # more roots than fit in the process-wide revision LRU.
    scoped = s.info.get("vks_read_only") or s.info.get("vks_completion_batch")
    local = s.info.setdefault("vks_selected_roots", {}) if scoped else {}
    if (pid, wanted) in local:
        return list(local[(pid, wanted)])
    lock, cache = service.__dict__.setdefault("_interactive_root_facts", (RLock(), OrderedDict()))
    with lock:
        missing = [rid for _eid, rid in wanted if (pid, rid) not in cache]
        for rid in missing:
            row = s.identity_map.get((Revision, (rid,), None))
            if row is not None and row.project_id == pid and s.info.get("vks_read_only") and s.info.get("vks_graph_read_facts"):
                cache[(pid, rid)] = revision_fact(row)
        for batch in chunks(rid for rid in missing if (pid, rid) not in cache):
            rows = (ReadingService(None).revision_rows(s, batch, joined=True) if s.info.get("vks_read_only")
                    else s.scalars(select(Revision).where(Revision.id.in_(batch), Revision.project_id == pid)))
            for row in rows:
                if row.project_id == pid:
                    cache[(pid, row.id)] = revision_fact(row)
        result = []
        for eid, rid in wanted:
            row = cache.get((pid, rid))
            if row and row.entity_id == eid and ROOT in row.metadata_json:
                result.append(row)
                cache.move_to_end((pid, rid))
        # Retain a bounded working set across transactions; a material draft
        # can have a prototype plus many separate document packages.
        while len(cache) > 64:
            cache.popitem(last=False)
    ReadingService(None).preload(s, result)
    s.info.setdefault("vks_prefetched", {}).update({(Revision, row.id): row for row in result})
    local[(pid, wanted)] = tuple(result)
    return result
