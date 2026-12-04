"""History and comparisons for exact material package identities."""

from collections import defaultdict
from dataclasses import dataclass, field
from heapq import merge

from sqlalchemy import and_, or_, select

from ..document_references import _revisions_without_body
from ..documents import DocumentService
from ..materials import ROOT
from ..models import Artifact, Entity, Release, Revision
from ..reading import chunks
from ..service import DomainError, sha
from .commits import commit_dto
from .domains import ChangePage, change_kind
from .models import CommitChange, ProjectCommit, RetentionRoot
from .service import _active_release, _cursor, _missing, _record_domain, _release_dto
from .state_tree import Change, StateTree, encode
from .storage import protected_read

DOCUMENT_PACKAGES = "document_packages"


def _incomplete():
    return DomainError("VKS_PACKAGE_SCOPE_INCOMPLETE", "此版本的资料包成员记录不完整，无法确定准确范围。", 409)


def base_members(session, pid, revision_ids):
    """Read exact declared identities without loading imported revision bodies."""
    declared = set(revision_ids)
    rows = {}
    for group in chunks(declared):
        rows.update({
            rid: (identity, kind)
            for rid, identity, kind in session.execute(
                select(Revision.id, Revision.entity_id, Entity.type)
                .join(Entity, Entity.id == Revision.entity_id)
                .where(Revision.id.in_(group), Revision.project_id == pid, Entity.project_id == pid)
            )
        })
    if declared != rows.keys():
        raise _incomplete()
    return rows


@dataclass
class PackageSnapshot:
    refs: dict[str, str]
    records: dict[str, dict]
    chapter_parents: dict[str, str] = field(default_factory=dict)

    def revisions(self):
        return {record["id"] for record in self.records.values()}


def package_snapshot(s, tree, pid, package_id, root, choices=None, *, include_sections=True):
    """Use the selected document revision to resolve the effective chapter map."""
    def read(identities):
        if choices is None:
            refs = {
                identity: ref for identity, ref in tree.find_many(pid, root, "entities", identities).items()
                if ref is not None
            }
            return refs, {identity: tree.record(ref) for identity, ref in refs.items()}
        selected = {identity: choices[identity] for identity in identities if identity in choices}
        rows = _revisions_without_body(s, selected.values())
        types = {}
        for group in chunks(selected):
            types.update(s.execute(select(Entity.id, Entity.type).where(
                Entity.project_id == pid, Entity.id.in_(group)
            )).tuples().all())
        records = {}
        for identity, rid in selected.items():
            row = rows.get(rid)
            if row is None or row.entity_id != identity or row.project_id != pid or identity not in types:
                raise _incomplete()
            records[identity] = {
                "id": row.id, "name": row.name, "entity_type": types[identity],
                "metadata_json": row.metadata_json, "artifact_id": row.artifact_id,
            }
        return {identity: sha(encode(record["id"])) for identity, record in records.items()}, records

    refs, rows = read([package_id])
    if package_id not in rows:
        return PackageSnapshot({}, {})
    metadata = rows[package_id]["metadata_json"].get(ROOT, {})
    if metadata.get("kind") != "documents":
        raise _missing()
    declared = base_members(s, pid, metadata.get("members", ()))
    doc_ids = {identity for identity, kind in declared.values() if kind == "document"}
    doc_refs, documents = read(doc_ids)
    if doc_ids != documents.keys() or any(row["entity_type"] != "document" for row in documents.values()):
        raise _incomplete()
    refs.update(doc_refs)
    rows.update(documents)
    if not include_sections:
        return PackageSnapshot(refs, rows)
    revisions = _revisions_without_body(s, (record["id"] for record in documents.values()))
    chapter_ids, chapter_parents = {}, {}
    for identity, record in documents.items():
        entity = s.get(Entity, identity)
        revision = revisions.get(record["id"])
        if entity is None or revision is None or revision.entity_id != identity:
            raise _incomplete()
        for chapter in DocumentService._sections(s, entity, revision):
            if chapter.entity_id in chapter_ids:
                raise _incomplete()
            chapter_ids[chapter.entity_id] = chapter.id
            chapter_parents[chapter.entity_id] = identity
    chapter_refs, chapters = read(chapter_ids.keys())
    if chapter_ids != {identity: row["id"] for identity, row in chapters.items()}:
        raise _incomplete()
    refs.update(chapter_refs)
    rows.update(chapters)
    return PackageSnapshot(refs, rows, chapter_parents)


def package_changes(before, after):
    for identity in sorted(before.refs.keys() | after.refs.keys()):
        if before.refs.get(identity) != after.refs.get(identity):
            yield Change("entities", identity, before.refs.get(identity), after.refs.get(identity))


def _scope(versions, s, tree, pid, package_id, commit_id, release_id, *, include_sections=True):
    if (commit_id is None) == (release_id is None):
        raise DomainError("VKS_INVALID_SCOPE", "请选择一个准确提交或命名版本")
    release = versions._named(s, pid, release_id) if release_id else None
    if release and release.storage_format == "legacy_manifest":
        choices = versions.reading.index(s, release).selections
        return _release_dto(release), package_snapshot(
            s, tree, pid, package_id, None, choices, include_sections=include_sections
        )
    commit = versions._commit(s, pid, release.commit_id if release else commit_id)
    facts = _release_dto(release) if release else {**commit_dto(commit), "storage_format": "state_root"}
    return facts, package_snapshot(s, tree, pid, package_id, commit.root_hash, include_sections=include_sections)


def package_documents(versions, actor, pid, package_id, commit_id, release_id):
    authorize = lambda s: versions._authorize(s, actor, pid)
    with protected_read(versions.service, authorize=authorize), versions.reading.db() as s:
        authorize(s)
        tree = StateTree(versions.service.objects, s)
        _, snapshot = _scope(versions, s, tree, pid, package_id, commit_id, release_id, include_sections=False)
        return sorted((
            {
                "stable_id": identity, "title": row["name"], "revision_id": row["id"],
                "path": row["metadata_json"].get("material_path") or (
                    artifact.relative_path if (artifact := s.get(Artifact, row["artifact_id"])) else ""
                ),
            }
            for identity, row in snapshot.records.items()
            if row["entity_type"] == "document" and row["metadata_json"].get("status") != "removed"
        ), key=lambda row: (row["title"], row["stable_id"]))


def compare_package(versions, actor, pid, payload):
    authorize = lambda s: versions._authorize(s, actor, pid)
    with protected_read(versions.service, authorize=authorize), versions.reading.db() as s:
        authorize(s)
        tree = StateTree(versions.service.objects, s)
        package_id = payload["package_id"]
        before, left = _scope(versions, s, tree, pid, package_id, payload.get("from_commit"), payload.get("from_release"))
        after, right = _scope(versions, s, tree, pid, package_id, payload.get("to_commit"), payload.get("to_release"))
        if not left.refs and not right.refs:
            raise _missing()
        page = ChangePage(payload["offset"], payload["limit"], domain=payload.get("domain"), statistics=True)
        legacy = any(facts["storage_format"] == "legacy_manifest" for facts in (before, after))
        if legacy:
            # Compare revision identity across legacy manifests and state roots.
            left.refs = {identity: sha(encode(row["id"])) for identity, row in left.records.items()}
            right.refs = {identity: sha(encode(row["id"])) for identity, row in right.records.items()}
        for change in package_changes(left, right):
            row = right.records.get(change.stable_id) or left.records[change.stable_id]
            section_details = {}
            if row["entity_type"] == "section":
                section_details = {
                    side: {"document_id": snapshot.chapter_parents[change.stable_id],
                           "section_revision_id": snapshot.records[change.stable_id]["id"]}
                    for side, snapshot in (("before_section", left), ("after_section", right))
                    if change.stable_id in snapshot.chapter_parents
                }
            category = _record_domain("entities", row)
            kind = change_kind(change.before, change.after)
            summary = {
                "collection": "entities", "stable_id": change.stable_id, "title": row["name"],
                "entity_type": row["entity_type"], "object_kind": row["metadata_json"].get(ROOT, {}).get("kind"),
                "before_ref": change.before, "after_ref": change.after, "change_kind": kind,
                **section_details, "domain": category,
            }
            page.add(category, kind, lambda summary=summary: summary)
        return {
            "from": before, "to": after, "algorithm": "legacy-selection-v1" if legacy else "state-tree-v1",
            **page.data(),
        }


def _candidate_sequences(s, pid, stable_ids, before, capacity):
    """Use the existing project/stable-id/sequence index, merging bounded pages."""
    pages = []
    for group in chunks(stable_ids):
        query = select(CommitChange.sequence).where(
            CommitChange.project_id == pid, CommitChange.collection == "entities", CommitChange.stable_id.in_(group)
        )
        if before is not None:
            query = query.where(CommitChange.sequence < before)
        pages.append(s.scalars(query.distinct().order_by(CommitChange.sequence.desc()).limit(capacity)).all())
    yield from merge(*pages, reverse=True)


def _package_names(versions, s, tree, pid, package_id, after, limit):
    query = select(Release).where(Release.project_id == pid, _active_release())
    if marker := _cursor(after):
        at, identity = marker
        query = query.where(or_(Release.created_at < at, and_(Release.created_at == at, Release.id < identity)))
    capacity = max(50, limit + 1)
    candidates = s.scalars(query.order_by(Release.created_at.desc(), Release.id.desc()).limit(capacity + 1)).all()
    items, partial, name, next_cursor = [], False, None, None
    for row in candidates[:capacity]:
        try:
            _, snapshot = _scope(versions, s, tree, pid, package_id, None, row.id, include_sections=False)
        except DomainError as error:
            if error.code not in {"VKS_CONTENT_PRUNED", "VKS_PACKAGE_SCOPE_INCOMPLETE"}:
                raise
            partial = True
            continue
        if not snapshot.refs:
            continue
        if len(items) == limit:
            next_cursor = items[-1]["created_at"] + "|" + items[-1]["release_id"]
            break
        name = name or snapshot.records[package_id]["name"]
        items.append({**_release_dto(row), "item_kind": "release", "retained": True,
                      "after_ref": snapshot.refs[package_id]})
    else:
        if len(candidates) > capacity:
            row = candidates[capacity - 1]
            next_cursor = row.created_at + "|" + row.id
    return {"items": items, "next_before": None, "next_cursor": next_cursor,
            "package_name": name, "partial_coverage": partial}


def package_history(versions, actor, pid, package_id, before, limit, *, named=False, after=None):
    authorize = lambda s: versions._authorize(s, actor, pid)
    with protected_read(versions.service, authorize=authorize), versions.reading.db() as s:
        authorize(s)
        package = s.get(Entity, package_id)
        if package is None or package.project_id != pid or package.type != "page":
            raise _missing()
        tree = StateTree(versions.service.objects, s)
        if named:
            return _package_names(versions, s, tree, pid, package_id, after, limit)
        # Newly imported document and chapter identities include their
        # stable package prefix. Adopting a pre-package project can preserve
        # older identities, so include the first declared members as well.
        # An update either reuses one of those adopted IDs or assigns a
        # package-prefixed identity. Avoid loading every import revision.
        prefix = "material." + package_id + "."
        stable_ids = {package_id, *s.scalars(select(Entity.id).where(
            Entity.project_id == pid, Entity.type.in_(("document", "section")),
            Entity.stable_key >= prefix, Entity.stable_key < prefix[:-1] + "/",
        ))}
        members = s.scalar(select(Revision.metadata_json[ROOT]["members"]).where(
            Revision.entity_id == package_id, Revision.project_id == pid,
            Revision.metadata_json[ROOT]["kind"].as_string() == "documents",
        ).order_by(Revision.created_at, Revision.id).limit(1))
        for group in chunks(members if isinstance(members, list) else ()):
            stable_ids.update(s.scalars(select(Revision.entity_id).where(
                Revision.id.in_(group), Revision.project_id == pid,
            )))
        capacity = max(50, limit + 1)
        candidates = []
        for sequence in _candidate_sequences(s, pid, stable_ids, before, capacity + 1):
            if not candidates or candidates[-1] != sequence:
                candidates.append(sequence)
                if len(candidates) > capacity:
                    break
        commits = s.execute(select(ProjectCommit, RetentionRoot.root_hash).outerjoin(
            RetentionRoot, and_(RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id),
        ).where(ProjectCommit.project_id == pid, ProjectCommit.sequence.in_(candidates[:capacity]))).all()
        # Parent and candidate selectors use exact IDs. Most records can
        # be classified by a root event or an immutable document revision
        # change without opening any chapters or unrelated contents.
        parents = {
            commit.id: root
            for commit, root in s.execute(select(ProjectCommit, RetentionRoot.root_hash).outerjoin(
                RetentionRoot, and_(RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id),
            ).where(ProjectCommit.project_id == pid, ProjectCommit.id.in_({
                commit.parent_id for commit, _ in commits if commit.parent_id
            })))
        }
        events = defaultdict(dict)
        for group in chunks(stable_ids):
            for event in s.scalars(select(CommitChange).where(
                CommitChange.project_id == pid, CommitChange.collection == "entities",
                CommitChange.stable_id.in_(group), CommitChange.sequence.in_(candidates[:capacity]),
            )):
                events[event.commit_id][event.stable_id] = event
        items, incomplete = [], False
        names_and_documents = {}
        name = None
        next_before = None
        for commit, root in sorted(commits, key=lambda row: row[0].sequence, reverse=True):
            previous = parents.get(commit.parent_id)
            changes = events[commit.id]
            direct = changes.get(package_id)
            if direct:
                old_ref, new_ref = direct.before_ref, direct.after_ref
                # The published change log remains readable after either
                # root is pruned. Only dereference the still-retained side.
                record = tree.record(new_ref) if root and new_ref else (
                    tree.record(old_ref) if previous and old_ref else {}
                )
                record_name = record.get("name")
            elif root is None or previous is None:
                incomplete = True
                continue
            else:
                selected_ref = tree.find(pid, root, "entities", package_id)
                if selected_ref is None:
                    continue
                if selected_ref not in names_and_documents:
                    record = tree.record(selected_ref)
                    metadata = record["metadata_json"].get(ROOT, {})
                    if metadata.get("kind") != "documents":
                        raise _missing()
                    declarations = base_members(s, pid, metadata.get("members", ()))
                    names_and_documents[selected_ref] = (
                        record["name"], {identity for identity, kind in declarations.values() if kind == "document"},
                    )
                record_name, documents = names_and_documents[selected_ref]
                # With the same active root, these document identities are
                # excluded from the record whenever this package is inactive.
                if not documents.intersection(changes):
                    old = package_snapshot(s, tree, pid, package_id, previous)
                    new = package_snapshot(s, tree, pid, package_id, root)
                    if old.refs == new.refs:
                        continue
                old_ref = new_ref = selected_ref
            if len(items) == limit:
                next_before = items[-1]["workspace_generation"]
                break
            name = name or record_name
            items.append({
                **commit_dto(commit), "storage_format": "state_root", "item_kind": "commit",
                "retained": root is not None, "collection": "entities", "before_ref": old_ref, "after_ref": new_ref,
            })
        else:
            if len(candidates) > capacity:
                next_before = candidates[capacity - 1]
        if not items and not candidates and before is None:
            raise _missing()
        return {"items": items, "next_before": next_before, "package_name": name, "partial_coverage": incomplete}
