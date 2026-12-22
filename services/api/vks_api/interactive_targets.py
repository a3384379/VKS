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
        lambda: tuple(
            s.scalars(
                select(Entity.id).where(
                    Entity.project_id == pid, Entity.type == "page", Entity.stable_key.startswith("material.")
                )
            )
        ),
    )


def selected_roots(service, s, pid, choices):
    """Resolve current logical roots, reusing only their immutable revision facts."""
    from .materials import ROOT
    from .reading import ReadingService

    wanted = tuple((eid, choices[eid]) for eid in package_root_ids(service, s, pid) if eid in choices)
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
            for row in s.scalars(select(Revision).where(Revision.id.in_(batch), Revision.project_id == pid)):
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
