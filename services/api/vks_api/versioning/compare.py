"""Compare exact legacy selection manifests with retained state-root versions."""

from sqlalchemy import select

from ..models import Entity, Revision, relation_payload
from ..reading import chunks
from ..service import sha
from .commits import commit_dto
from .comparison_details import ComparisonDetails
from .domains import ChangePage, change_domain, change_kind, prototype_action, same_property_definitions
from .models import GraphSelection, LegacyReleaseRoot
from .projection import columns
from .service import _release_dto
from .state_tree import StateTree, encode
from .storage import protected_read


def _content(tree, session, pid, commit, release, reading):
    if commit:
        rows = {key: tree.record(value) for key, value in tree.items(pid, commit.root_hash, "entities")}
    else:
        choices = reading.index(session, release).selections
        rows = {}
        for batch in chunks(choices.values()):
            for entity, revision in session.execute(
                select(Entity, Revision)
                .join(Revision, Revision.entity_id == Entity.id)
                .where(Revision.id.in_(batch), Entity.project_id == pid)
            ):
                rows[entity.id] = {
                    "id": revision.id,
                    "name": revision.name,
                    "entity_type": entity.type,
                    "metadata_json": revision.metadata_json,
                    "content_sha256": revision.content_sha256,
                }
    return {
        identity: {
            "revision_id": row["id"],
            "title": row["name"],
            "entity_type": row["entity_type"],
            "content_sha256": row["content_sha256"],
            "object_kind": row["metadata_json"].get("material_package", {}).get("kind"),
            **({"point_action": True} if prototype_action(row["metadata_json"]) else {}),
        }
        for identity, row in rows.items()
    }


def _relations(s, pid, rows, display):
    items = [relation_payload(row) for row in rows]
    endpoints = {row[key] for row in items for key in ("from_revision_id", "to_revision_id")}
    entities = {}
    for group in chunks(endpoints):
        revisions = s.execute(select(Revision.id, Revision.entity_id, Revision.name).where(
            Revision.project_id == pid, Revision.id.in_(group),
        ))
        for revision_id, entity_id, title in revisions:
            entities[revision_id] = entity_id
            if display:
                display.endpoint_names[revision_id] = title
    result = {}
    for relation in items:
        start, end = relation["from_revision_id"], relation["to_revision_id"]
        pair = [entities.get(start, start), entities.get(end, end), relation["relation_type"]]
        value = {
            key: relation.get(key)
            for key in ("from_revision_id", "to_revision_id", "excluded", "validity_status", "causal_basis", "reason")
        }
        result.setdefault(sha(encode(pair)), {"title": relation["relation_type"], "relations": []})["relations"].append(
            value
        )
    for row in result.values():
        row["relations"].sort(key=encode)
    return result


def _snapshot_details(tree, s, pid, commit, release, reading, display):
    if commit:

        def records(name):
            return {key: tree.record(ref) for key, ref in tree.items(pid, commit.root_hash, name)}

        reference_rows = [row["payload"]["reference"] for row in records("references").values()]
        return {
            "relations": _relations(s, pid, records("relations").values(), display),
            "references": {row["id"]: row for row in reference_rows},
            "embeds": records("embeds"),
            "properties": records("properties"),
            "graphs": records("graphs"),
            "shared_views": {
                key: {"title": row["name"], "definition": row["definition_json"]}
                for key, row in records("shared_views").items()
                if not row["archived"]
            },
        }
    index = reading.index(s, release)
    details = {"relations": _relations(s, pid, release.manifest_json["relations"], display)}
    if index.reference_maps is not None:
        details["references"] = {row["id"]: row for row in index.reference_snapshot["references"]}
    if index.embed_by_document is not None:
        details["embeds"] = index.embed_by_document
    if index.knowledge_property_schema is not None:
        details["properties"] = {"definitions": index.knowledge_property_schema}
    if "knowledge_saved_views" in release.manifest_json:
        shared_views = {}
        for view in index.knowledge_saved_views:
            if view["visibility"] != "project" or view.get("archived"):
                continue
            definition = view["definition"]
            # A dynamic view is frozen to the release that captures it.
            if definition["scope"] == {"mode": "frozen", "release_id": release.id}:
                definition = {**definition, "scope": {"mode": "dynamic"}}
            shared_views[view["view_id"]] = {"title": view["name"], "definition": definition}
        details["shared_views"] = shared_views
    mapping = s.get(LegacyReleaseRoot, release.id)
    if mapping and mapping.manifest_sha256 == release.manifest_sha256 and mapping.graph_coverage == "recorded-release-sidecars":
        details["graphs"] = dict(tree.records(pid, mapping.root_hash, "graphs"))
    else:
        archived = s.scalars(select(GraphSelection).where(
            GraphSelection.project_id == pid, GraphSelection.release_id == release.id,
        )).all()
        if archived:
            details["graphs"] = {f"{row.release_id}/{row.graph_key}": columns(row) for row in archived}
    return details


def _comparison_item(collection, key, old, new, display):
    displayed = new or old
    metadata = (
        {field: displayed[field] for field in ("title", "entity_type", "object_kind")}
        if collection == "entities"
        else (
            {"title": displayed.get("title") or displayed.get("graph_key")} if isinstance(displayed, dict) else {}
        )
    )
    return {
        "collection": collection,
        "stable_id": key,
        **metadata,
        **(display.describe(collection, old, new) if display else {}),
        "before_ref": sha(encode(old)) if old else None,
        "after_ref": sha(encode(new)) if new else None,
        "change_kind": change_kind(old, new),
    }


def compare_scopes(versions, actor, pid, payload, *, checkpoint=None, collect=None, preflight=None, statistics=False):
    left_id, right_id = payload.get("from_commit"), payload.get("to_commit")
    left_rid, right_rid = payload.get("from_release"), payload.get("to_release")
    offset, limit = payload.get("offset", 0), payload.get("limit", 100)
    service = versions.service
    pagination = {
        "offset": offset, "limit": limit, "checkpoint": checkpoint, "collect": collect,
        "domain": payload.get("domain"), "statistics": statistics,
    }
    if left_id and right_id:
        return versions.compare(actor, pid, left_id, right_id, **pagination)
    with (
        protected_read(service, authorize=lambda s: versions._authorize(s, actor, pid)),
        versions.reading.db() as s,
    ):
        versions._authorize(s, actor, pid)
        left = versions._named(s, pid, left_rid) if left_rid else None
        right = versions._named(s, pid, right_rid) if right_rid else None
        left_id = left.commit_id if left else left_id
        right_id = right.commit_id if right else right_id
        if left_id and right_id:
            # This branch resolves names exactly once. The ordinary tree diff
            # then uses the retained immutable commits.
            left_scope = _release_dto(left) if left else None
            right_scope = _release_dto(right) if right else None
        else:
            tree = StateTree(service.objects, s)
            commit_l = versions._commit(s, pid, left_id) if left_id else None
            commit_r = versions._commit(s, pid, right_id) if right_id else None
            from_scope = _release_dto(left) if left else commit_dto(commit_l)
            to_scope = _release_dto(right) if right else commit_dto(commit_r)
            page = ChangePage(offset, limit, domain=payload.get("domain"), statistics=statistics, collect=collect)
            unavailable = []
            if not (left and right and left.id == right.id):
                if preflight is not None:
                    cost = sum(
                        len(release.manifest_json["relations"]) + len(versions.reading.index(s, release).selections)
                        for release in (left, right)
                        if release and release.storage_format == "legacy_manifest"
                    )
                    for commit in (commit_l, commit_r):
                        if commit:
                            cost += sum(ref.members for ref in tree._collections(pid, commit.root_hash).values())
                    preflight(cost)
                display = ComparisonDetails(s, pid, service.objects) if page.counts is not None else None
                old = _snapshot_details(tree, s, pid, commit_l, left, versions.reading, display)
                new = _snapshot_details(tree, s, pid, commit_r, right, versions.reading, display)
                old["entities"] = _content(tree, s, pid, commit_l, left, versions.reading)
                new["entities"] = _content(tree, s, pid, commit_r, right, versions.reading)
                if "graphs" not in old.keys() & new.keys():
                    unavailable.append("graphs")
                for collection in sorted(old.keys() & new.keys()):
                    before, after = old[collection], new[collection]
                    for key in sorted(before.keys() | after.keys()):
                        if checkpoint is not None:
                            checkpoint()
                        prior, current = before.get(key), after.get(key)
                        if prior == current or same_property_definitions(collection, key, prior, current):
                            continue
                        displayed = current or prior
                        category = change_domain(
                            collection,
                            displayed.get("entity_type") if collection == "entities" else None,
                            displayed.get("object_kind") if collection == "entities" else None,
                            point_action=collection == "entities" and displayed.get("point_action", False),
                        ) if page.counts is not None else None
                        page.add(category, change_kind(prior, current),
                                 lambda: _comparison_item(collection, key, prior, current, display))
            return {
                "from": from_scope,
                "to": to_scope,
                "algorithm": "legacy-selection-v1",
                **page.data(),
                **({"unavailable_domains": unavailable} if unavailable and page.counts is not None else {}),
            }
    compared = versions.compare(actor, pid, left_id, right_id, **pagination)
    if left_scope:
        compared["from"] = left_scope
    if right_scope:
        compared["to"] = right_scope
    return compared
