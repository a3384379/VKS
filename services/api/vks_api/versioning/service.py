"""Permission-checked project version operations, shared by API clients."""

from __future__ import annotations

from itertools import batched
from urllib.parse import urlencode

from sqlalchemy import and_, case, func, literal, or_, select, union_all
from sqlalchemy.orm import aliased, defer, load_only

from ..documents import DocumentService
from ..materials import ROOT, MaterialService, MaterialTrash, StudioWorkspace, TrashMaterial
from ..models import Analysis, Artifact, Entity, Release, Revision, uid
from ..reading import ReadingService
from ..service import DomainError, sha
from .commits import commit_dto, locked_head, publish, working_analysis
from .comparison_details import ComparisonDetails
from .domains import (
    ChangePage,
    change_domain,
    change_domain_expression,
    change_kind,
    empty_breakdown,
    empty_counts,
    prototype_action,
    same_property_definitions,
    with_change_entity,
    working_inventory,
)
from .models import (
    GRAPH_SOURCE_RELEASE_PREFIX,
    CommitChange,
    FrozenVersionView,
    ProjectCommit,
    ProjectHead,
    RetentionRoot,
)
from .projection import WorkspaceProjection
from .state_tree import Change, StateTree, encode
from .storage import protected_read, write_fence


def _missing():
    return DomainError("VKS_NOT_FOUND", "未找到可读取的版本或对象", 404)


def _active_release():
    return (
        ~Release.release_no.startswith("embed-dependency-")
        & ~select(MaterialTrash.target_id).where(
            MaterialTrash.project_id == Release.project_id,
            MaterialTrash.target_id == Release.id,
            MaterialTrash.kind.in_(("version", "purged_version")),
        ).correlate(Release).exists()
    )


def _listed_release():
    return _active_release() & ~Release.release_no.startswith(GRAPH_SOURCE_RELEASE_PREFIX)


def _release_dto(release):
    common = {
        "release_id": release.id,
        "release_no": release.release_no,
        "name": release.change_note,
        "created_at": release.created_at,
        "storage_format": release.storage_format,
    }
    if release.storage_format == "state_root":
        return {**common, "commit_id": release.commit_id, "root_hash": release.root_hash}
    return {**common, "manifest_sha256": release.manifest_sha256}


def _cursor(value):
    if value is None:
        return None
    stamp, separator, identity = value.partition("|")
    if not separator or not 1 <= len(stamp) <= 40 or not 1 <= len(identity) <= 36:
        raise DomainError("VKS_INVALID_INPUT", "版本历史游标无效")
    return stamp, identity


def _change_summary(tree, change, *, include_previous=True, display=None):
    digest = change.after or (change.before if include_previous else None)
    data = tree.record(digest) if digest else {}
    record = data if isinstance(data, dict) else {}
    details = {}
    if display and (change.collection in {"relations", "evidence", "properties"} or
                    _record_domain(change.collection, record) == "prototype_points"):
        before = tree.record(change.before) if change.before and include_previous else None
        after = record if change.after else None
        details = display.describe(change.collection, before, after)
    return {
        **details,
        "collection": change.collection,
        "stable_id": change.stable_id,
        "title": record.get("name") or record.get("title") or record.get("graph_key") or record.get("relative_path") or record.get("relation_type"),
        "entity_type": record.get("entity_type"),
        "object_kind": record.get("metadata_json", {}).get("material_package", {}).get("kind"),
        "before_ref": change.before,
        "after_ref": change.after,
        "change_kind": change_kind(change.before, change.after),
    }


def _record_domain(collection, item):
    metadata = item.get("metadata_json", {})
    return change_domain(
        collection, item.get("entity_type"), metadata.get("material_package", {}).get("kind"),
        point_action=prototype_action(metadata), path=item.get("relative_path") or "",
    )


def _tree_change_domain(tree, change):
    if change.collection in {"entities", "artifacts"}:
        item = tree.record(change.after or change.before)
        if isinstance(item, dict):
            return _record_domain(change.collection, item)
    return change_domain(change.collection)


def capture_workspace(
    service, s, actor_id, pid, *, kind, expected=None, relation_changes=None, evidence_additions=None,
    document_base=None, check_document=False,
):
    head = locked_head(s, pid, expected)
    write_fence(s)
    analysis = working_analysis(s, pid)
    if analysis is None:
        raise DomainError("VKS_INVALID_SCOPE", "项目没有可编辑工作区", 409)
    if head is None:
        from .graphs import archive_workspace_graphs

        archive_workspace_graphs(service, s, pid)
    projection = WorkspaceProjection(service, s, analysis, head)
    if document_base and not projection.use_document_base(document_base):
        relation_changes = evidence_additions = None
    changes = projection.changes(relation_changes=relation_changes, evidence_additions=evidence_additions)
    receipt = publish(
        s,
        service.objects,
        actor_id,
        analysis,
        changes,
        expected=head.workspace_generation if head else 0,
        kind=kind,
        tree=projection.tree,
    )
    if check_document:
        projection.remember(receipt["root_hash"])
    s.info.setdefault("v5_captured_projects", set()).add(pid)
    return receipt


class VersionService:
    def __init__(self, service):
        self.service = service
        self.reading = ReadingService(service)

    def _authorize(self, s, actor, pid, scope="knowledge:read"):
        project = self.service.require(s, actor, pid, scope)
        # Summaries and structural comparisons can reveal restricted membership.
        # Whole-project history requires the complete-source permission ceiling.
        self.service.require(s, actor, pid, "source:read")
        self.service.require(s, actor, pid, "trace:read")
        return project

    def authorize_read_scope(self, s, actor, pid, release_id):
        if release_id:
            return self.service.require(s, actor, pid, "knowledge:read")
        return self._authorize(s, actor, pid)

    def _commit(self, s, pid, commit_id):
        commit = s.get(ProjectCommit, commit_id)
        if commit is None or commit.project_id != pid:
            raise _missing()
        if s.get(RetentionRoot, ("commit", commit.id)) is None:
            raise DomainError("VKS_CONTENT_PRUNED", "该自动记录的内容已清理", 409)
        return commit

    def _named(self, s, pid, release_id):
        release = s.get(Release, release_id, options=(defer(Release.manifest_json),))
        facts = s.info.get("vks_graph_read_facts")
        batched = facts and facts.project == pid and release_id in facts.releases
        if (
            release is None or release.project_id != pid or release.release_no.startswith("embed-dependency-")
            or (release_id in facts.purged if batched else
                s.get(MaterialTrash, (pid, "purged_version", release_id)) is not None)
        ):
            raise _missing()
        if release.storage_format == "state_root":
            commit = self._commit(s, pid, release.commit_id)
            if commit.root_hash != release.root_hash:
                raise DomainError("VKS_OBJECT_CORRUPT", "保存版本与提交摘要不一致", 409)
        else:
            self.reading.index(s, release)
        return release

    def describe_scope(self, pid, data):
        selected = (
            {
                "selected_release": data["release_id"],
            }
            if data.get("release_id")
            else ({"selected_commit": data["commit_id"]} if data.get("commit_id") else {})
        )
        identity = {
            key: data.get(key)
            for key in (
                "storage_format",
                "release_id",
                "commit_id",
                "root_hash",
                "manifest_sha256",
                "workspace_generation",
                "read_only",
            )
        }
        return {
            **data,
            "project_id": pid,
            "scope_fingerprint": sha(encode({"project_id": pid, **identity})),
            "studio_url": self.service.studio_base_url
            + "/#"
            + urlencode(
                {
                    "project": pid,
                    "view": "versions",
                    "version_tab": "history",
                    **selected,
                }
            ),
        }

    def set_default(self, actor, pid, release_id, key):
        with self.service.db() as s:
            project = self._authorize(s, actor, pid, "project:manage")
            locked_head(s, pid)
            write_fence(s)

            def save():
                release = self._named(s, pid, release_id)
                if (release.release_no.startswith(GRAPH_SOURCE_RELEASE_PREFIX)
                        or s.get(MaterialTrash, (pid, "version", release_id)) is not None):
                    raise _missing()
                project.current_release_id = release.id
                self.service.audit(s, actor, pid, "version.read_default", release.id)
                return self.describe_scope(pid, {**_release_dto(release), "read_only": True})

            return self.service.idem(s, actor, pid, "version.read_default", key, {"release_id": release_id}, save)

    def context(self, actor, pid, *, commit_id=None, release_id=None, selector=None, package_id=None):
        with self.reading.db() as s:
            if release_id or selector in ("default", "latest_saved"):
                project = self.service.require(s, actor, pid, "knowledge:read")
            else:
                project = self._authorize(s, actor, pid)
            if (
                sum(bool(value) for value in (commit_id, release_id, selector)) > 1
                or (package_id and (commit_id or release_id or selector))
            ):
                raise DomainError("VKS_INVALID_SCOPE", "只能选择一个版本范围")
            if selector == "default":
                release_id = s.scalar(select(Release.id).where(
                    Release.id == project.current_release_id, Release.project_id == pid, _active_release(),
                ))
                if not release_id:
                    return {}
            elif selector in ("latest_saved", "recent_baseline"):
                release_id = s.scalar(
                    select(Release.id)
                    .where(
                        Release.project_id == pid,
                        _listed_release(),
                    )
                    .order_by(Release.created_at.desc(), Release.id.desc())
                    .limit(1)
                )
                if selector == "recent_baseline" and release_id is None:
                    commit_id = s.scalar(
                        select(ProjectCommit.id)
                        .join(RetentionRoot, and_(
                            RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id,
                        ))
                        .where(ProjectCommit.project_id == pid)
                        .order_by(ProjectCommit.sequence)
                        .limit(1)
                    )
            elif selector:
                raise DomainError("VKS_INVALID_SCOPE", "未知版本范围")
            if release_id:
                return self.describe_scope(pid, {**_release_dto(self._named(s, pid, release_id)), "read_only": True})
            if commit_id:
                return self.describe_scope(
                    pid,
                    {
                        **commit_dto(self._commit(s, pid, commit_id)),
                        "storage_format": "state_root",
                        "read_only": True,
                    },
                )
            if selector:
                raise _missing()
            self.service.require(s, actor, pid, "knowledge:edit")
            head = s.get(ProjectHead, pid)
            commit = self._commit(s, pid, head.head_commit_id) if head else None
            package_status = {}
            if package_id:
                tree = StateTree(self.service.objects, s)
                ref = tree.find(pid, commit.root_hash, "entities", package_id) if commit else None
                record = tree.record(ref) if ref else {}
                package_status["active_document_package"] = record.get("metadata_json", {}).get(ROOT, {}).get("kind") == "documents"
            return self.describe_scope(
                pid,
                {
                    **(commit_dto(commit) if commit else {"workspace_generation": 0}),
                    "storage_format": "state_root",
                    "read_only": False,
                    **package_status,
                },
            )

    def history(self, actor, pid, *, after=None, limit=50, domain=None, kind="all", query=None,
                statistics=False, summaries=False, statistics_only=False):
        with self.reading.db() as s:
            self._authorize(s, actor, pid)
            commits_feed = select(
                ProjectCommit.created_at.label("stamp"), ProjectCommit.id.label("identity"),
                literal("commit").label("kind"), ProjectCommit.id.label("anchor"),
            ).where(ProjectCommit.project_id == pid)
            releases_feed = select(
                Release.created_at.label("stamp"), Release.id.label("identity"),
                literal("release").label("kind"), Release.commit_id.label("anchor"),
            ).where(Release.project_id == pid, _listed_release())
            if query := (query or "").strip().lower():
                commits_feed = commits_feed.where(func.lower(ProjectCommit.kind).contains(query, autoescape=True))
                releases_feed = releases_feed.where(or_(
                    func.lower(Release.change_note).contains(query, autoescape=True),
                    func.lower(Release.release_no).contains(query, autoescape=True),
                ))
            feed = (
                commits_feed if kind == "commit" else releases_feed if kind == "release"
                else union_all(commits_feed, releases_feed)
            ).subquery()
            statement = select(feed)
            category = change_domain_expression()

            def totals():
                from ..reading import cached_read

                return cached_read(s, "vks_history_totals", (pid, actor.id, kind, query), compute_totals)

            def compute_totals():
                groups = with_change_entity(
                    select(category, func.count(func.distinct(feed.c.identity)))
                    .select_from(feed)
                    .join(CommitChange, and_(CommitChange.commit_id == feed.c.anchor, CommitChange.project_id == pid))
                    .group_by(category)
                )
                return {
                    "total": s.scalar(select(func.count()).select_from(feed)),
                    "domain_counts": {**empty_counts(), **dict(s.execute(groups).all())},
                    "workspace_counts": working_inventory(self.service, s, pid),
                }

            if statistics_only:
                return totals()
            if domain:
                statement = statement.where(with_change_entity(
                    select(CommitChange.commit_id)
                    .select_from(CommitChange)
                    .where(
                        CommitChange.commit_id == feed.c.anchor, CommitChange.project_id == pid, category == domain,
                    )
                ).correlate(feed).exists())
            if marker := _cursor(after):
                stamp, identity = marker
                statement = statement.where(
                    or_(feed.c.stamp < stamp, and_(feed.c.stamp == stamp, feed.c.identity < identity))
                )
            rows = s.execute(statement.order_by(feed.c.stamp.desc(), feed.c.identity.desc()).limit(limit + 1)).all()
            selected = rows[:limit]
            commits = {item.identity for item in selected if item.kind == "commit"}
            releases = {item.identity for item in selected if item.kind == "release"}
            info = {
                commit.id: {
                    **commit_dto(commit),
                    "storage_format": "state_root",
                    "item_kind": "commit",
                    "retained": retained,
                }
                for commit, retained in s.execute(
                    select(ProjectCommit, RetentionRoot.owner_id.is_not(None))
                    .outerjoin(
                        RetentionRoot, and_(RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id)
                    )
                    .where(ProjectCommit.id.in_(commits))
                )
            }
            info.update(
                {
                    release.id: {
                        **_release_dto(release), "item_kind": "release",
                        **({"actor_id": release.published_by} if statistics or summaries else {}),
                    }
                    for release in s.scalars(select(Release).options(load_only(
                        Release.id, Release.release_no, Release.change_note, Release.created_at,
                        Release.storage_format, Release.commit_id, Release.root_hash, Release.manifest_sha256,
                        Release.published_by,
                    )).where(Release.id.in_(releases)))
                }
            )
            result = {
                "items": [info[row.identity] for row in selected],
                "next_cursor": f"{selected[-1].stamp}|{selected[-1].identity}" if len(rows) > limit else None,
                "has_more": len(rows) > limit,
            }
            if not (statistics or summaries):
                return result
            from ..identity import UserIdentity

            anchors = {row.anchor for row in selected if row.anchor}
            by_record = {anchor: empty_counts() for anchor in anchors}
            if anchors:
                records = with_change_entity(
                    select(CommitChange.commit_id, category, func.count())
                    .select_from(CommitChange)
                    .where(CommitChange.commit_id.in_(anchors), CommitChange.project_id == pid)
                    .group_by(CommitChange.commit_id, category)
                )
                for anchor, group, count in s.execute(records):
                    by_record[anchor][group] = count
            authors = {item["actor_id"] for item in result["items"] if item.get("actor_id")}
            author_names = dict(s.execute(
                select(UserIdentity.id, UserIdentity.display_name).where(UserIdentity.id.in_(authors))
            ).all())
            for row, item in zip(selected, result["items"], strict=True):
                if row.anchor:
                    item["domain_counts"] = by_record[row.anchor]
                if author := author_names.get(item.get("actor_id")):
                    item["actor_name"] = author
            if statistics:
                result.update(totals())
                if domain:
                    result["total"] = result["domain_counts"][domain]
            return result

    def version_trash(self, actor, pid, *, after=None, limit=50):
        with self.reading.db() as s:
            self._authorize(s, actor, pid)
            purged = aliased(MaterialTrash)
            statement = (
                select(Release, MaterialTrash.deleted_at)
                .join(MaterialTrash, and_(MaterialTrash.project_id == Release.project_id,
                    MaterialTrash.target_id == Release.id, MaterialTrash.kind == "version"))
                .where(Release.project_id == pid, ~Release.release_no.startswith("embed-dependency-"), ~select(purged.target_id)
                    .where(purged.project_id == pid, purged.target_id == Release.id, purged.kind == "purged_version")
                    .correlate(Release).exists())
            )
            if marker := _cursor(after):
                stamp, identity = marker
                statement = statement.where(or_(
                    MaterialTrash.deleted_at < stamp,
                    and_(MaterialTrash.deleted_at == stamp, Release.id < identity),
                ))
            rows = s.execute(statement.order_by(MaterialTrash.deleted_at.desc(), Release.id.desc()).limit(limit + 1)).all()
            page = rows[:limit]
            workspace = s.get(StudioWorkspace, pid)
            return {
                "items": [{**_release_dto(release), "deleted_at": deleted_at} for release, deleted_at in page],
                "next_cursor": f"{page[-1][1]}|{page[-1][0].id}" if len(rows) > limit else None,
                "can_restore": bool(workspace and self.service._can(s, actor, pid, "knowledge:edit")),
            }

    def set_version_deleted(self, actor, pid, release_id, deleted, key):
        with self.reading.db() as s:
            self._authorize(s, actor, pid, "knowledge:edit")
            release = self._named(s, pid, release_id)
            if release.release_no.startswith(("embed-dependency-", GRAPH_SOURCE_RELEASE_PREFIX)):
                raise _missing()
            workspace = s.get(StudioWorkspace, pid)
            analysis = s.get(Analysis, workspace.analysis_set_id) if workspace else None
            if analysis is None or analysis.state != "draft":
                raise DomainError("VKS_INVALID_SCOPE", "当前工作区不可编辑", 409)
            aid, sequence = analysis.id, analysis.selection_version
        form = TrashMaterial(analysis_set_id=aid, kind="version", target_id=release_id, deleted=deleted)
        return MaterialService(self.service).trash(actor, pid, form, str(sequence), key)

    def save_workspace(self, actor, pid, payload, key, *, session=None, intermediate=None):
        """Pin a Studio selection without creating a second analysis.

        Legacy internal source pins contain only name and analysis_set_id.
        Studio and export always request a settled snapshot, even with no pins.
        """
        if intermediate is None:
            intermediate = payload.keys() <= {"name", "analysis_set_id"}
        return self.save_named(actor, pid, payload, None, key, session=session, intermediate=intermediate)

    def save_named(self, actor, pid, payload, expected, key, *, session=None, intermediate=False):
        from .checkpoint import check_document_pins, workspace_session

        with workspace_session(self.service, actor, pid, payload, key, session=session,
                               expected=expected, intermediate=intermediate) as s:
            self._authorize(s, actor, pid, "knowledge:edit")
            # Keep one lock order for operations manipulating a project's head.
            locked_head(s, pid)
            write_fence(s)

            def save():
                from ..graph_stability import require_settled
                from .graphs import archive_workspace_graphs, capture_graph_gap_statuses, graph_workspace

                head = locked_head(s, pid, expected)
                tree = StateTree(self.service.objects, s)
                root = s.get(ProjectCommit, head.head_commit_id).root_hash if head else None
                managed_graphs = graph_workspace(tree, pid, root)
                if aid := payload.get("analysis_set_id"):
                    analysis = working_analysis(s, pid)
                    if analysis is None or analysis.id != aid:
                        raise DomainError("VKS_INVALID_SCOPE", "请选择当前可编辑工作区", 409)
                    if (selection := payload.get("expected_selection_version")) is not None:
                        self.service._version(analysis.selection_version, selection)
                    if not intermediate:
                        require_settled(s, pid, aid, actor)
                    check_document_pins(s, pid, aid, payload.get("expected_documents", ()))
                    s.flush()
                    unchanged = False
                    if managed_graphs:
                        prepared = s.info.pop("vks_checkpoint_review", None)
                        review = None
                        if prepared and prepared[0] == (
                            actor, pid, aid, analysis.selection_version, head.head_commit_id, root,
                        ):
                            _, review, unchanged = prepared
                        capture_graph_gap_statuses(self.service, s, actor, pid, analysis, head, review=review)
                    elif head is not None:
                        archive_workspace_graphs(self.service, s, pid)
                    if unchanged:
                        # Graph publication above may have advanced the head.
                        # Preserve the normal observed-commit sync receipt.
                        captured = publish(
                            s, self.service.objects, actor.id, analysis, {},
                            expected=head.workspace_generation, kind="workspace.checkpoint",
                        )
                        s.info.setdefault("v5_captured_projects", set()).add(pid)
                    else:
                        captured = capture_workspace(
                            self.service, s, actor.id, pid, kind="workspace.checkpoint",
                            expected=head.workspace_generation if head else 0,
                        )
                    commit = self._commit(s, pid, captured["commit_id"])
                elif cid := payload.get("commit_id"):
                    commit = self._commit(s, pid, cid)
                elif head:
                    analysis = working_analysis(s, pid)
                    if analysis:
                        require_settled(s, pid, analysis.id, actor)
                    if managed_graphs and analysis:
                        capture_graph_gap_statuses(self.service, s, actor, pid, analysis, head)
                    current = head.head_commit_id
                    if not managed_graphs and archive_workspace_graphs(self.service, s, pid):
                        reconciled = capture_workspace(
                            self.service, s, actor.id, pid, kind="graph.archive_legacy", expected=expected,
                        )
                        current = reconciled["commit_id"]
                    commit = self._commit(s, pid, current)
                else:
                    first = capture_workspace(self.service, s, actor.id, pid, kind="workspace.initialize", expected=0)
                    commit = self._commit(s, pid, first["commit_id"])
                rid = uid()
                row = Release(
                    id=rid,
                    project_id=pid,
                    release_no=f"v5-{rid}",
                    change_note=payload["name"],
                    published_by=actor.id,
                    storage_format="state_root",
                    commit_id=commit.id,
                    root_hash=commit.root_hash,
                )
                s.add(row)
                s.add(RetentionRoot(kind="release", owner_id=rid, root_hash=commit.root_hash))
                s.flush()
                if refs := payload.get("saved_views"):
                    from ..knowledge_views import freeze_saved_views

                    tree = StateTree(self.service.objects, s)
                    ref = tree.find(pid, commit.root_hash, "properties", "definitions")
                    schema = tree.record(ref) if ref else None
                    for view in freeze_saved_views(self.service, s, actor, pid, rid, refs, schema):
                        s.add(FrozenVersionView(release_id=rid, view_id=view["view_id"], definition=view))
                self.service.audit(s, actor, pid, "version.name", rid)
                from ..graph_evolution_schedule import record_event
                from ..integration_sync import record

                record(s, pid, "release", rid, role="named", scope_id=commit.id)
                if (head := s.get(ProjectHead, pid)) and head.head_commit_id == commit.id:
                    record_event(s, pid, "saved_version")
                return _release_dto(row)

            return self.service.idem(
                s, actor, pid, "version.workspace.name" if "analysis_set_id" in payload else "version.name",
                key, {**payload, "expected_generation": expected}, save
            )

    def compare(
        self, actor, pid, before, after, *, offset=0, limit=100, parent=False, checkpoint=None, collect=None,
        domain=None, statistics=False,
    ):
        with (
            protected_read(self.service, authorize=lambda s: self._authorize(s, actor, pid)),
            self.reading.db() as s,
        ):
            self._authorize(s, actor, pid)
            right = self._commit(s, pid, after)
            previous = right.parent_id if parent else before
            display = ComparisonDetails(s, pid, self.service.objects) if statistics or domain else None
            if parent and previous and s.get(RetentionRoot, ("commit", previous)) is None:
                left = s.get(ProjectCommit, previous)
                if left is None or left.project_id != pid:
                    raise _missing()
                tree = StateTree(self.service.objects, s)
                query = select(CommitChange).where(CommitChange.commit_id == right.id)
                order = (CommitChange.collection, CommitChange.stable_id)
                if statistics or domain:
                    category = change_domain_expression()
                    operation = case(
                        (CommitChange.after_ref.is_(None), "removed"),
                        (CommitChange.before_ref.is_(None), "added"),
                        else_="modified",
                    )
                    grouped = with_change_entity(
                        select(category, operation, func.count()).select_from(CommitChange)
                        .where(CommitChange.commit_id == right.id).group_by(category, operation)
                    )
                    counts, breakdown = empty_counts(), empty_breakdown()
                    for domain_name, kind, count in s.execute(grouped):
                        counts[domain_name] += count
                        breakdown[domain_name][kind] = count
                    total = counts[domain] if domain else sum(counts.values())
                    categorized = with_change_entity(query.add_columns(category))
                    if domain:
                        categorized = categorized.where(category == domain)
                    found = s.execute(categorized.order_by(*order).offset(offset).limit(limit)).all()
                else:
                    counts = None
                    total = s.scalar(select(func.count()).select_from(query.subquery()))
                    found = [(row, None) for row in s.scalars(query.order_by(*order).offset(offset).limit(limit))]
                items = []
                for row, category_name in found:
                    item = _change_summary(
                        tree, Change(row.collection, row.stable_id, row.before_ref, row.after_ref), include_previous=False, display=display,
                    )
                    if category_name:
                        item["domain"] = category_name
                        if category_name == "documents" and not item["entity_type"]:
                            item["entity_type"] = "document"
                        if category_name == "prototypes" and not item["object_kind"]:
                            item["object_kind"] = "prototype"
                    items.append(item)
                return {
                    "from": {**commit_dto(left), "retained": False},
                    "to": commit_dto(right),
                    "algorithm": "state-tree-v1",
                    "items": items,
                    "total": total,
                    "next_offset": offset + limit if total > offset + limit else None,
                    **({"domain_counts": counts, "domain_breakdown": breakdown} if counts is not None else {}),
                }
            left = self._commit(s, pid, previous) if previous else None
            tree = StateTree(self.service.objects, s)
            page = ChangePage(offset, limit, domain=domain, statistics=statistics, collect=collect)
            changes = tree.compare(
                pid, left.root_hash if left else None, right.root_hash, checkpoint=checkpoint, prefetch=True,
            )
            for batch in batched(changes, 400):
                refs = []
                for change in batch:
                    if change.collection == "properties" and change.before and change.after:
                        refs.extend((change.before, change.after))
                    elif page.counts is not None and change.collection in {"entities", "artifacts"}:
                        refs.append(change.after or change.before)
                tree.prefetch_objects(refs)
                for change in batch:
                    if (
                        change.collection == "properties" and change.before and change.after
                        and same_property_definitions(
                            change.collection, change.stable_id, tree.record(change.before), tree.record(change.after),
                        )
                    ):
                        continue
                    category = _tree_change_domain(tree, change) if page.counts is not None else None
                    page.add(category, change_kind(change.before, change.after),
                             lambda change=change: _change_summary(tree, change, display=display))
            return {
                "from": commit_dto(left) if left else None,
                "to": commit_dto(right),
                "algorithm": "state-tree-v1",
                **page.data(),
            }

    def object_history(self, actor, pid, stable_id, *, before=None, limit=50, domain=None):
        with self.reading.db() as s:
            self._authorize(s, actor, pid)
            query = (
                select(CommitChange, ProjectCommit, RetentionRoot.owner_id.is_not(None))
                .join(ProjectCommit, ProjectCommit.id == CommitChange.commit_id)
                .outerjoin(
                    RetentionRoot, and_(RetentionRoot.kind == "commit", RetentionRoot.owner_id == ProjectCommit.id)
                )
                .where(
                    CommitChange.project_id == pid,
                )
            )
            if domain == "graphs" and "/" not in stable_id:
                graph_versions = (
                    select(CommitChange.commit_id, func.min(CommitChange.stable_id).label("variant"))
                    .where(
                        CommitChange.project_id == pid,
                        CommitChange.collection == "graphs",
                        (CommitChange.stable_id == stable_id) |
                        CommitChange.stable_id.endswith("/" + stable_id, autoescape=True),
                    )
                    .group_by(CommitChange.commit_id)
                ).subquery()
                query = query.join(graph_versions, and_(
                    graph_versions.c.commit_id == CommitChange.commit_id,
                    graph_versions.c.variant == CommitChange.stable_id,
                    CommitChange.collection == "graphs",
                ))
            else:
                query = query.where(CommitChange.stable_id == stable_id)
            if before is not None:
                query = query.where(CommitChange.sequence < before)
            rows = s.execute(query.order_by(CommitChange.sequence.desc()).limit(limit + 1)).all()
            return {
                "items": [
                    {
                        **commit_dto(commit),
                        "storage_format": "state_root",
                        "retained": retained,
                        "collection": change.collection,
                        "before_ref": change.before_ref,
                        "after_ref": change.after_ref,
                    }
                    for change, commit, retained in rows[:limit]
                ],
                "next_before": rows[limit - 1][0].sequence if len(rows) > limit else None,
            }

    def document_catalog(self, actor, pid, *, commit_id=None, release_id=None):
        from ..document_references import _revisions_without_body

        with (
            protected_read(self.service, authorize=lambda s: self.authorize_read_scope(s, actor, pid, release_id)),
            self.reading.db() as s,
        ):
            self.authorize_read_scope(s, actor, pid, release_id)
            if (commit_id is None) == (release_id is None):
                raise DomainError("VKS_INVALID_SCOPE", "指定准确的提交或保存版本")
            if release_id:
                release = self._named(s, pid, release_id)
                if release.storage_format == "legacy_manifest":
                    index = self.reading.index(s, release)
                    rows = _revisions_without_body(s, index.selections.values()).values()
                    self.reading.preload(s, rows)
                    return sorted(
                        (
                            {
                                "stable_id": row.entity_id,
                                "title": row.name,
                                "revision_id": row.id,
                                "path": row.metadata_json.get("material_path")
                                or (artifact.relative_path if (artifact := s.get(Artifact, row.artifact_id)) else ""),
                            }
                            for row in rows
                            if s.get(Entity, row.entity_id).type == "document"
                            and self.service._visible_revision(s, actor, pid, row)
                        ),
                        key=lambda row: (row["title"], row["stable_id"]),
                    )
                commit_id = release.commit_id
            commit = self._commit(s, pid, commit_id)
            tree = StateTree(self.service.objects, s)
            from .export import snapshot_fact

            def document_records():
                return {
                    stable_id: row for stable_id, row in tree.records(pid, commit.root_hash, "entities")
                    if row["entity_type"] == "document" and row["metadata_json"].get("status") != "removed"
                }

            documents = snapshot_fact(self.service, tree, pid, commit.root_hash, "documents", document_records)
            by_id = _revisions_without_body(s, (row["id"] for row in documents.values()))
            self.reading.preload(s, by_id.values())
            return sorted(
                (
                    {
                        "stable_id": stable_id,
                        "title": row["name"],
                        "revision_id": row["id"],
                        "path": row["metadata_json"].get("material_path")
                        or (artifact.relative_path if (artifact := s.get(Artifact, row["artifact_id"])) else ""),
                    }
                    for stable_id, row in documents.items()
                    if self.service._visible_revision(s, actor, pid, by_id.get(row["id"]))
                ),
                key=lambda row: (row["title"], row["stable_id"]),
            )

    def document(self, actor, pid, stable_id, *, commit_id=None, release_id=None, snippet=False, section_revision_id=None):
        from ..document_presentation import presentation_at_root, presentation_for_release

        with (
            protected_read(self.service, authorize=lambda s: self.authorize_read_scope(s, actor, pid, release_id)),
            self.reading.db() as s,
        ):
            self.authorize_read_scope(s, actor, pid, release_id)
            if (commit_id is None) == (release_id is None):
                raise DomainError("VKS_INVALID_SCOPE", "指定准确的提交或保存版本")
            release = self._named(s, pid, release_id) if release_id else None
            if release:
                commit_id = release.commit_id
                if release.storage_format == "legacy_manifest":
                    choices = self.reading.index(s, release).selections
                    revision_id = choices.get(stable_id)
                    revision = s.get(Revision, revision_id) if revision_id else None
                    document = s.get(Entity, stable_id)
                    if (
                        not document
                        or document.type != "document"
                        or not self.service._visible_revision(s, actor, pid, revision)
                    ):
                        raise _missing()
                    service = DocumentService(self.service)
                    sections = service._sections(s, document, revision, release.analysis_set_id)
                    if section_revision_id:
                        sections = self._snippet_section(sections, section_revision_id)
                    if not all(self.service._visible_revision(s, actor, pid, part) for part in sections):
                        raise _missing()
                    if snippet:
                        selected = sections[0] if section_revision_id else revision
                        if choices.get(selected.entity_id) != selected.id:
                            raise _missing()
                        return self._snippet_document(revision, selected.content, _release_dto(release))
                    return {
                        **service._dto(s, document, revision, release.analysis_set_id, sections=sections),
                        "presentation": presentation_for_release(s, release),
                        "scope": _release_dto(release),
                        "read_only": True,
                    }
            commit = self._commit(s, pid, commit_id)
            tree = StateTree(self.service.objects, s)
            key = tree.find(pid, commit.root_hash, "entities", stable_id)
            if key is None:
                raise _missing()
            document = tree.record(key)
            if document["entity_type"] != "document":
                raise _missing()
            revision = s.get(Revision, document["id"])
            if not self.service._visible_revision(s, actor, pid, revision):
                raise _missing()
            doc = s.get(Entity, stable_id)
            sections = DocumentService(self.service)._sections(s, doc, revision, commit.analysis_set_id)
            if section_revision_id:
                sections = self._snippet_section(sections, section_revision_id)
            if not all(self.service._visible_revision(s, actor, pid, part) for part in sections):
                raise _missing()
            for section in sections:
                section_key = tree.find(pid, commit.root_hash, "entities", section.entity_id)
                if section_key is None or tree.record(section_key)["id"] != section.id:
                    raise DomainError("VKS_OBJECT_CORRUPT", "历史章节成员与文档不一致", 409)
            if section_revision_id:
                document = tree.record(section_key)
            markdown = self.service.objects.read(document["payload_hash"], session=s).decode("utf-8")
            scope = commit_dto(commit)
            if release:
                if not (self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")):
                    scope = {}
                scope.update(_release_dto(release))
            if snippet:
                return self._snippet_document(revision, markdown, scope)
            return {
                **DocumentService(self.service)._dto(s, doc, revision, sections=sections),
                "markdown": markdown,
                "presentation": presentation_at_root(tree, pid, commit.root_hash),
                "scope": scope,
                "read_only": True,
            }

    @staticmethod
    def _snippet_section(sections, revision_id):
        for section in sections:
            if section.id == revision_id:
                return [section]
        raise _missing()

    @staticmethod
    def _snippet_document(revision, markdown, scope):
        return {"entity_revision_id": revision.id, "markdown": markdown, "scope": scope}

    def save_document(self, actor, pid, stable_id, payload, row_version, expected, key):
        from .tracking import DocumentChanges

        with self.service.db() as s:
            self._authorize(s, actor, pid, "knowledge:edit")
            locked_head(s, pid)
            write_fence(s)

            def save():
                head = locked_head(s, pid, expected)
                analysis = working_analysis(s, pid)
                if not analysis or analysis.id != payload["analysis_set_id"]:
                    raise DomainError("VKS_INVALID_SCOPE", "文档保存必须使用当前工作区")
                if head is None:
                    initialized = capture_workspace(
                        self.service, s, actor.id, pid, kind="workspace.initialize", expected=0
                    )
                    generation = initialized["workspace_generation"]
                else:
                    generation = expected
                # DocumentService can insert reference relations in bulk. Track those
                # identifiers alongside flushed rows while saving this document.
                changes = DocumentChanges(analysis.id)
                s.info["v5_document_changes"] = changes
                try:
                    result = DocumentService(self.service).save_draft(actor, stable_id, payload, row_version, session=s)
                    if result["entity_revision_id"] == payload["base_revision_id"]:
                        current = self._commit(s, pid, initialized["commit_id"] if head is None else head.head_commit_id)
                        return {
                            "document_id": stable_id, "revision_id": result["entity_revision_id"],
                            "commit": {**commit_dto(current), "no_op": True, "new_stored_bytes": 0},
                        }
                    receipt = capture_workspace(
                        self.service,
                        s,
                        actor.id,
                        pid,
                        kind="document.save",
                        expected=generation,
                        **changes.projection_options(),
                    )
                finally:
                    s.info.pop("v5_document_changes", None)
                return {"document_id": stable_id, "revision_id": result["entity_revision_id"], "commit": receipt}

            return self.service.idem(
                s,
                actor,
                pid,
                "version.document.save",
                key,
                {"document_id": stable_id, "row_version": row_version, "generation": expected, "value": payload},
                save,
            )
