"""Retire detached prototype anchors in the draft, keeping immutable history."""

from collections import defaultdict

from sqlalchemy import select

from .materials import ROOT, MaterialService, SaveMaterialVersion, match_target, roots
from .models import Entity, Relation, Revision, Selection
from .reassociation_batches import pending_migration
from .service import DomainError


def target_decision(target, before, after, bound):
    """Labels can suggest a destination, but cannot authorize moving a binding."""
    if (
        not after
        or target.get("state")
        or target.get("open_steps")
        or not match_target(target, before)
        or match_target(target, after)
    ):
        return "uncertain", None
    selector = target["selector"]
    if selector != "body" and not selector.startswith(("#", "[data-", "[id=")):
        return "uncertain", None
    # The inventory may also include positional aliases of each stable selector.
    candidates = [
        t
        for t in after
        if (t["selector"] == "body") == (selector == "body")
        and (t["label"] == target["label"] or (selector != "body" and t["selector"] == selector))
    ]
    if not candidates:
        return "removed", None
    matches = [t for t in candidates if (t["route"], t["selector"], tuple(t["frame_path"])) in bound]
    if len(matches) == 1 and all(
        t == matches[0]
        or (
            t["route"] == matches[0]["route"]
            and ":nth-of-type(" in t["selector"]
            and t["label"] == matches[0]["label"]
            and t["frame_path"] == matches[0]["frame_path"]
        )
        for t in candidates
    ):
        return "covered", matches[0]
    return "uncertain", None


def _visible(service, s, actor, pid, ids):
    return all(service._visible_revision(s, actor, pid, s.get(Revision, rid)) for rid in ids)


def _save(service, s, actor, analysis, key, title):
    analysis.selection_version += 1
    s.flush()
    return MaterialService(service).save_workspace_version(
        actor,
        analysis.project_id,
        SaveMaterialVersion.model_construct(
            analysis_set_id=analysis.id, name=title, expected_selection_version=analysis.selection_version
        ),
        key,
        session=s,
    )["id"]


def retire(service, s, actor, analysis, run, checkpoint, job, semantic=None):
    pid, aid = analysis.project_id, analysis.id
    scope = (Relation.project_id == pid, Relation.analysis_set_id == aid, ~Relation.excluded)
    broken = list(
        s.scalars(
            select(Relation).where(
                *scope,
                Relation.relation_type == "has_business_point",
                Relation.validity_status == "broken",
            )
        )
    )
    if not broken or pending_migration(s, pid, aid):
        return
    decisions = {}
    if semantic:
        from .prototype_semantics import gap_model_config, inputs

        config, material, decisions, confidence = semantic
        if (
            gap_model_config(service, actor, pid, session=s) != config
            or inputs(service, s, actor, pid, aid, config) != material
        ):
            raise DomainError("VKS_VERSION_CONFLICT", "依据或模型设置已变化", 412)
    current = {r.entity_id: r for r in roots(s, pid, aid) if r.metadata_json[ROOT]["kind"] == "prototype"}
    packages = {r.artifact_id for r in current.values()}
    choices = dict(
        s.execute(
            select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == aid)
        ).all()
    )
    selected_ids = set(choices.values())
    # A replacement import can assign fresh logical identities even when a
    # chapter was merely moved. Never infer absence from the old ID alone.
    live_sections = list(
        s.execute(
            select(Revision.name, Revision.semantic_content_sha256)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .join(Entity, Entity.id == Revision.entity_id)
            .where(Selection.analysis_set_id == aid, Entity.type == "section")
        )
    )
    names = {name.strip().casefold() for name, _ in live_sections}
    digests = {digest for _, digest in live_sections if digest}

    def disappeared(ref):
        section = s.get(Revision, ref.to_revision_id)
        return (
            s.get(Entity, section.entity_id).type == "section"
            and section.entity_id not in choices
            and section.name.strip().casefold() not in names
            and section.semantic_content_sha256 not in digests
        )

    links = defaultdict(list)
    bound = defaultdict(dict)
    endpoints = {rid for edge in broken for rid in (edge.from_revision_id, edge.to_revision_id)}
    actions = {
        r.id: r
        for r in s.scalars(
            select(Revision)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .join(Relation, Relation.from_revision_id == Revision.id)
            .where(*scope, Selection.analysis_set_id == aid, Relation.relation_type == "has_business_point")
        )
    }
    for edge in s.scalars(
        select(Relation).where(
            *scope,
            (
                Relation.relation_type.in_(["has_business_point", "supported_by_section"])
                | Relation.from_revision_id.in_(endpoints)
                | Relation.to_revision_id.in_(endpoints)
            ),
        )
    ):
        links[edge.from_revision_id].append(edge)
        links[edge.to_revision_id].append(edge)
        if edge.relation_type == "has_business_point" and edge.validity_status == "valid":
            action = actions.get(edge.from_revision_id)
            if not action:
                continue
            anchor = action.metadata_json.get("interactive_anchor")
            if anchor and choices.get(action.entity_id) == action.id:
                t = anchor["target"]
                bound[anchor["package_id"]][t["route"], t["selector"], tuple(t["frame_path"])] = edge
    old = defaultdict(list)
    for row in s.scalars(
        select(Revision).where(
            Revision.project_id == pid,
            Revision.entity_id.in_(current),
            Revision.artifact_id.in_(
                {actions[e.from_revision_id].artifact_id for e in broken if e.from_revision_id in actions}
            ),
        )
    ):
        if ROOT in row.metadata_json:
            old[row.artifact_id].append(row)
    receipts = []
    plans = []
    for edge in broken:
        action = s.get(Revision, edge.from_revision_id)
        point = s.get(Revision, edge.to_revision_id)
        anchor = action.metadata_json.get("interactive_anchor")
        if not anchor or anchor["package_id"] in packages or edge.metadata_json.get("cleanup_restored"):
            continue
        if any(choices.get(x.entity_id) != x.id for x in (action, point)):
            continue
        refs = [
            r for r in links[point.id] if r.from_revision_id == point.id and r.relation_type == "supported_by_section"
        ]
        ids = [action.id, point.id, *(r.to_revision_id for r in refs)]
        if not _visible(service, s, actor, pid, ids):
            continue
        record = {"action": action.id, "point": point.id, "revisions": ids, "reason": "uncertain"}
        receipts.append(record)
        if len(old[anchor["package_id"]]) != 1 or action.artifact_id != anchor["package_id"]:
            continue
        prior = old[anchor["package_id"]][0]
        latest = current[prior.entity_id]
        if not _visible(service, s, actor, pid, [prior.id, latest.id]):
            receipts.pop()
            continue
        ids.extend([prior.id, latest.id])
        before, after = prior.metadata_json[ROOT], latest.metadata_json[ROOT]
        if (
            before.get("warnings")
            or before.get("format") not in {"html", "static-site", "charge-prototype"}
            or any((m.get("inventory") or {}).get("truncated") for m in (before, after))
            or before["format"] != after.get("format")
            or after.get("warnings")
            or after.get("base_revision_id") != prior.id
        ):
            continue
        if len(links[action.id]) != 1 or len(links[point.id]) != 1 + len(refs):
            record["reason"] = "shared"
            continue
        # On simultaneous package and document replacement migration can stop
        # at the missing action before updating the citation validity flag.
        missing = [r for r in refs if r.metadata_json.get("origin") != "prototype_inspection" and disappeared(r)]
        generated = [
            r
            for r in refs
            if r.metadata_json.get("origin") == "prototype_inspection" and not r.manual_lock and r not in missing
        ]
        if not missing or len(missing) + len(generated) != len(refs):
            record["reason"] = "retained"
            continue
        targets = bound[latest.artifact_id]
        reason, candidate = target_decision(
            anchor["target"], before.get("targets", []), after.get("targets", []), targets
        )
        kind, destination = decisions.get(action.id, ("uncertain", None))
        proposed = material.get(destination) if destination else None
        if before["format"] == "charge-prototype" and not destination:
            # Offline bundles can expose only a subset of runtime controls.
            # Absence from the static inventory alone is never proof of removal.
            continue
        create = proposed and "target" in proposed
        if destination:
            if not proposed:
                continue
            successor = (
                proposed["target"] if create else actions[destination].metadata_json["interactive_anchor"]["target"]
            )
            if create:
                key = successor["route"], successor["selector"], tuple(successor["frame_path"])
                if key in targets:
                    continue
                reason, candidate = target_decision(
                    anchor["target"], before["targets"], after["targets"], {*targets, key}
                )
            found = match_target(successor, after["targets"])
            if (
                reason == "uncertain"
                or not found
                or found["label"] != successor["label"]
                or (candidate and candidate != found)
            ):
                continue
            candidate, reason = found, kind
        elif semantic and action.id in material and kind == "uncertain":
            continue
        if candidate and not create:
            dest = targets[candidate["route"], candidate["selector"], tuple(candidate["frame_path"])]
            if destination and dest.from_revision_id != destination:
                continue
            other = s.get(Revision, dest.to_revision_id)
            proof = [
                e
                for e in links[other.id]
                if e.relation_type == "supported_by_section"
                and e.validity_status == "valid"
                and e.to_revision_id in selected_ids
            ]
            if not proof or choices.get(other.entity_id) != other.id:
                continue
            ids.extend([dest.from_revision_id, other.id, *(e.to_revision_id for e in proof)])
            if not _visible(service, s, actor, pid, ids):
                receipts.pop()
                continue
            record["destination"] = dest.from_revision_id
        if reason == "uncertain":
            continue
        plans.append((record, action, point, edge, refs, latest, reason, len(missing), len(generated), destination))

    # Validate the entire group before writing any part of a merge.
    created = {}
    planned = {plan[1].id for plan in plans}
    for record, action, point, edge, refs, latest, reason, missing_count, generated_count, destination in plans:
        if destination:
            sources = {k for k, (_, dest) in decisions.items() if dest == destination}
            if not sources <= planned:
                continue
            item = material[destination]
            if "target" in item:
                from .prototype_successors import create_binding

                if destination not in created:
                    created[destination] = create_binding(
                        service,
                        s,
                        actor,
                        analysis,
                        item,
                        config["model_id"],
                        min(confidence[k] for k in sources),
                        run.id,
                    )
                saved = created[destination]
                record["destination"] = saved.from_revision_id
                record["revisions"].extend([saved.from_revision_id, saved.to_revision_id, item["revision"]])
        # Exclusion is distinct from validity and lock state. Never modify a
        # section, the generated observation document or a saved explanation.
        record.update(
            current_package=latest.id, reason=reason, citations=missing_count, supplements=generated_count, edges={}
        )
        for row in [edge, *refs]:
            row.excluded = True
            row.row_version += 1
            record["edges"][row.id] = row.row_version
        for rev in (action, point):
            s.delete(s.get(Selection, (aid, rev.entity_id)))
    if not receipts:
        return
    checkpoint["cleanup"] = receipts
    applied = [x for x in receipts if x.get("edges")]
    if applied:
        release = _save(service, s, actor, analysis, "cleanup." + run.id, "自动维护 · 归档失效入口")
        checkpoint.update(cleanup_release=release, release_id=release)
        job.input_json = {**job.input_json, "expected_selection_version": analysis.selection_version}
        checkpoint["steps"] = [*checkpoint.get("steps", []), {"action": "save_snapshot", "state": "completed"}]
        service.audit(s, actor, pid, "knowledge.prototype.retire", run.id)
    checkpoint["steps"] = [
        *checkpoint.get("steps", []),
        *(
            {"action": "retire_binding", "state": "completed"}
            if x.get("edges")
            else {"action": "review_binding", "state": "waiting_input"}
            for x in receipts
        ),
    ]


def project_cleanup(service, s, actor, run, compact):
    records = run.checkpoint_json.get("cleanup", [])
    if not records:
        return {}
    # Pin all related rows for this transaction, but evaluate every grant
    # through the original predicate, including absent and foreign revisions.
    if s.info.get("vks_read_only"):
        from .reading import ReadingService

        ReadingService(service).revision_rows(
            s, {rid for record in records for rid in record["revisions"]}, metadata_only=True,
        )
    if any(not _visible(service, s, actor, run.project_id, x["revisions"]) for x in records):
        from .knowledge_maintenance import _missing

        raise _missing()
    details = []
    if not compact:
        for record in records:
            action = s.get(Revision, record["action"])
            target = action.metadata_json["interactive_anchor"]["target"]
            destination = None
            if dest := record.get("destination"):
                other = s.get(Revision, dest).metadata_json["interactive_anchor"]["target"]
                destination = other["route"] + " · " + other["label"]
            details.append(
                {
                    "title": action.name,
                    "route": target["route"],
                    "selector": target["selector"],
                    "reason": record["reason"],
                    "destination": destination,
                    "citations": record.get("citations", 0),
                    "supplements": record.get("supplements", 0),
                }
            )
    return {
        "cleanup": details,
        "cleanup_release_id": run.checkpoint_json.get("cleanup_release"),
        "restored_release_id": run.checkpoint_json.get("restored_release"),
    }


def restore(service, s, actor, analysis, run, expected):
    pid, aid = analysis.project_id, analysis.id
    service._version(analysis.selection_version, expected)
    checkpoint = run.checkpoint_json

    def conflict():
        raise DomainError("VKS_VERSION_CONFLICT", "关联、资料版本或维护状态已变化，无法撤回本次归档", 409)

    if not checkpoint.get("cleanup_release") or checkpoint.get("restored_release") or pending_migration(s, pid, aid):
        conflict()
    project_cleanup(service, s, actor, run, True)
    for record in checkpoint["cleanup"]:
        if not record.get("edges"):
            continue
        latest = s.get(Revision, record["current_package"])
        choice = s.get(Selection, (aid, latest.entity_id))
        if not choice or choice.entity_revision_id != latest.id:
            conflict()
        pair = [record["action"], record["point"]]
        if s.scalar(
            select(Relation.id)
            .where(
                Relation.analysis_set_id == aid,
                ~Relation.excluded,
                Relation.from_revision_id.in_(pair) | Relation.to_revision_id.in_(pair),
            )
            .limit(1)
        ):
            conflict()
        for rid in pair:
            row = s.get(Revision, rid)
            if s.get(Selection, (aid, row.entity_id)):
                conflict()
            s.add(Selection(analysis_set_id=aid, entity_id=row.entity_id, entity_revision_id=rid))
        for eid, version in record["edges"].items():
            edge = s.get(Relation, eid, with_for_update=True)
            if (
                not edge
                or edge.project_id != pid
                or edge.analysis_set_id != aid
                or not edge.excluded
                or edge.row_version != version
                or edge.from_revision_id not in pair
            ):
                conflict()
            edge.excluded = False
            edge.row_version += 1
            if edge.relation_type == "has_business_point":
                edge.metadata_json = {**edge.metadata_json, "cleanup_restored": True}
    release = _save(service, s, actor, analysis, "restore-cleanup." + run.id, "撤回自动维护 · 恢复旧关联")
    run.checkpoint_json = {**checkpoint, "restored_release": release}
    service.audit(s, actor, pid, "knowledge.prototype.restore", run.id)
