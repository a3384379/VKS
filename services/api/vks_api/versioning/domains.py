"""Classify immutable changes for Studio's version navigation."""

from typing import get_args

from sqlalchemy import and_, case, func, or_, select

from ..materials import StudioWorkspace
from ..models import Artifact, Entity, Revision, Selection
from ..object_store import CorruptObject
from .contracts import VersionDomain
from .models import CommitChange, ProjectCommit, ProjectHead
from .state_tree import StateTree

DOMAINS = get_args(VersionDomain)
COLLECTION_DOMAINS = {
    "graphs": "graphs",
    "relations": "relations",
    "evidence": "evidence",
    "references": "references",
    "embeds": "references",
    "properties": "properties",
}


def empty_counts():
    return dict.fromkeys(DOMAINS, 0)


def same_property_definitions(collection, key, before, after):
    """Compare the versioned definitions while retaining their write guards."""
    return (
        collection == "properties" and key == "definitions"
        and before is not None and after is not None
        and before["properties"] == after["properties"]
    )


def _package_kind():
    return Revision.metadata_json["material_package"]["kind"].as_string()


def empty_breakdown():
    return {domain: dict.fromkeys(("added", "modified", "removed"), 0) for domain in DOMAINS}


def change_kind(before, after):
    return "modified" if before is not None and after is not None else "added" if after is not None else "removed"


def prototype_action(metadata):
    return bool(metadata.get("prototype_action") or metadata.get("interactive_anchor"))


def change_domain(collection, entity_type=None, object_kind=None, *, point_action=False, path=""):
    # Package counts are independent of their authored points and support records.
    if collection == "entities":
        if entity_type == "document":
            return "documents"
        if object_kind == "prototype":
            return "prototypes"
        if entity_type == "business_point" or (entity_type == "action" and point_action):
            return "prototype_points"
    if collection == "artifacts" and path.startswith("prototype-points/"):
        return "prototype_points"
    return COLLECTION_DOMAINS.get(collection, "other")


def change_domain_expression():
    # CommitChange references content hashes, so classify old history with
    # the immutable logical entity, even if the old contents were pruned.
    prototype = select(Revision.id).where(
        Revision.entity_id == Entity.id,
        Revision.project_id == Entity.project_id,
        _package_kind() == "prototype",
    ).correlate(Entity).exists()
    point_action = select(Revision.id).where(
        Revision.entity_id == Entity.id,
        Revision.project_id == Entity.project_id,
        or_(*(Revision.metadata_json[key].as_string().is_not(None)
              for key in ("prototype_action", "interactive_anchor"))),
    ).correlate(Entity).exists()
    point_asset = select(Artifact.id).where(
        Artifact.project_id == CommitChange.project_id,
        Artifact.id == CommitChange.stable_id,
        Artifact.relative_path.startswith("prototype-points/", autoescape=True),
    ).correlate(CommitChange).exists()
    return case(
        (and_(CommitChange.collection == "entities", Entity.type == "document"), "documents"),
        (and_(CommitChange.collection == "entities", Entity.type == "page", prototype), "prototypes"),
        (and_(CommitChange.collection == "entities",
              or_(Entity.type == "business_point", and_(Entity.type == "action", point_action))), "prototype_points"),
        (and_(CommitChange.collection == "artifacts", point_asset), "prototype_points"),
        *((CommitChange.collection == collection, domain) for collection, domain in COLLECTION_DOMAINS.items()),
        else_="other",
    )


def with_change_entity(statement):
    return statement.outerjoin(Entity, and_(
        CommitChange.collection == "entities",
        Entity.id == CommitChange.stable_id,
        Entity.project_id == CommitChange.project_id,
    ))


def working_inventory(service, session, pid):
    inventory = {}
    workspace = session.get(StudioWorkspace, pid)
    if workspace:
        selection = (
            select(func.count())
            .select_from(Selection)
            .join(Entity, Entity.id == Selection.entity_id)
            .join(Revision, Revision.id == Selection.entity_revision_id)
            .where(Selection.analysis_set_id == workspace.analysis_set_id, Entity.project_id == pid)
        )
        status = Revision.metadata_json["status"].as_string()
        inventory["documents"] = session.scalar(
            selection.where(Entity.type == "document", or_(status.is_(None), status != "removed"))
        )
        inventory["prototypes"] = session.scalar(selection.where(Entity.type == "page", _package_kind() == "prototype"))
    if head := session.get(ProjectHead, pid):
        commit = session.get(ProjectCommit, head.head_commit_id)
        if commit:
            try:
                tree = StateTree(service.objects, session)
                graphs = {identity.rpartition("/")[2] for identity, _ in tree.items(pid, commit.root_hash, "graphs")}
            except CorruptObject:
                # History identities remain readable even when a content root is missing.
                return inventory
            inventory["graphs"] = len(graphs)
    return inventory


class ChangePage:
    """Count every change before applying the requested domain and page."""

    def __init__(self, offset, limit, *, domain=None, statistics=False, collect=None):
        self.offset, self.limit = offset, limit
        self.domain = domain
        self.collect = collect
        self.counts = empty_counts() if statistics or domain else None
        self.breakdown = empty_breakdown() if self.counts is not None else None
        self.items = []
        self.total = 0

    def add(self, category, kind, summary):
        if self.counts is not None:
            self.counts[category] += 1
            self.breakdown[category][kind] += 1
        if self.domain and self.domain != category:
            return
        if self.collect is not None or self.offset <= self.total < self.offset + self.limit:
            item = summary()
            if self.counts is not None:
                item["domain"] = category
            if self.collect is not None:
                self.collect(item)
            else:
                self.items.append(item)
        self.total += 1

    def data(self):
        stop = self.offset + self.limit
        return {
            "items": self.items,
            "total": self.total,
            "next_offset": stop if stop < self.total else None,
            **({"domain_counts": self.counts, "domain_breakdown": self.breakdown} if self.counts is not None else {}),
        }
