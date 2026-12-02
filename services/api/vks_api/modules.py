"""Project business modules with independent, permission-filtered memberships."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import ClassVar

from fastapi import Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from .knowledge import SourceConnector, SourceSnapshot
from .models import Artifact, Base, Entity, Identified, Revision, uid
from .reading import ReadingService, chunks, project_prototype_metadata


def fail(code, message, status=422):
    from .service import DomainError

    raise DomainError(code, message, status)


class BusinessModule(Identified, Base):
    __tablename__ = "business_module"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("business_module.id"), nullable=True)
    key: Mapped[str] = mapped_column(String(96))
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    __mapper_args__: ClassVar[dict] = {"version_id_col": row_version}


class ModuleEntity(Base):
    __tablename__ = "module_entity"
    module_id: Mapped[str] = mapped_column(ForeignKey("business_module.id"), primary_key=True)
    entity_id: Mapped[str] = mapped_column(ForeignKey("entity.id"), primary_key=True)


class ModuleSource(Base):
    __tablename__ = "module_source"
    module_id: Mapped[str] = mapped_column(ForeignKey("business_module.id"), primary_key=True)
    source_snapshot_id: Mapped[str] = mapped_column(ForeignKey("source_snapshot.id"), primary_key=True)


class ModuleConnector(Base):
    __tablename__ = "module_connector"
    module_id: Mapped[str] = mapped_column(ForeignKey("business_module.id"), primary_key=True)
    connector_id: Mapped[str] = mapped_column(ForeignKey("source_connector.id"), primary_key=True)


@dataclass
class ModuleBindings:
    entity_ids: set[str] = field(default_factory=set)
    source_snapshot_ids: set[str] = field(default_factory=set)
    connector_ids: set[str] = field(default_factory=set)

    @classmethod
    def from_input(cls, payload):
        return cls(
            set(payload.get("entity_ids", [])),
            set(payload.get("source_snapshot_ids", [])),
            set(payload.get("connector_ids", [])),
        )


@dataclass
class ModuleScope:
    entities: set[str]
    snapshots: dict[str, set[str]]
    managed_connectors: set[str]
    connector_entities: dict[str, set[str]]


class ModuleService:
    def __init__(self, service):
        self.service = service
        self.reading = ReadingService(service)

    def _baseline(self, s, actor, pid, analysis_set_id=None, release_id=None):
        analysis, release = self.reading.baseline(s, actor, pid, analysis_set_id, release_id)
        choices, _ = self.reading.selections(s, analysis, release)
        return analysis, choices

    def _module(self, s, pid, mid):
        module = s.get(BusinessModule, mid)
        if not module or module.project_id != pid:
            fail("VKS_NOT_FOUND", "未找到业务模块", 404)
        return module

    def _parent(self, s, pid, mid, parent_id):
        visited = {mid}
        while parent_id:
            if parent_id in visited:
                fail("VKS_INVALID_INPUT", "模块树不能形成循环")
            visited.add(parent_id)
            parent_id = self._module(s, pid, parent_id).parent_id

    @staticmethod
    def _bindings(s, module_ids):
        bindings = {mid: ModuleBindings() for mid in module_ids}
        for batch in chunks(bindings):
            for model, column, field_name in (
                (ModuleEntity, ModuleEntity.entity_id, "entity_ids"),
                (ModuleSource, ModuleSource.source_snapshot_id, "source_snapshot_ids"),
                (ModuleConnector, ModuleConnector.connector_id, "connector_ids"),
            ):
                for mid, member in s.execute(select(model.module_id, column).where(model.module_id.in_(batch))):
                    getattr(bindings[mid], field_name).add(member)
        return bindings

    def _context(self, s, actor, pid, analysis, choices, bindings):
        """Project only facts that a stored or requested binding can reference."""
        wanted = set()
        source_ids = set()
        connector_ids = set()
        for binding in bindings:
            wanted.update(binding.entity_ids)
            source_ids.update(binding.source_snapshot_ids)
            connector_ids.update(binding.connector_ids)

        # A reader can see selected entities in a connector's logical source
        # without having permission to see the connector itself.
        connector_keys = {}
        for batch in chunks(connector_ids):
            connector_keys.update(
                s.execute(
                    select(SourceConnector.id, SourceConnector.key).where(
                        SourceConnector.project_id == pid, SourceConnector.id.in_(batch)
                    )
                ).all()
            )
        connector_snapshots = defaultdict(set)
        for batch in chunks(set(connector_keys.values())):
            for sid, key in s.execute(
                select(SourceSnapshot.id, SourceSnapshot.source_key).where(
                    SourceSnapshot.project_id == pid, SourceSnapshot.source_key.in_(batch)
                )
            ):
                source_ids.add(sid)
                connector_snapshots[key].add(sid)

        snapshots = defaultdict(set)
        listed_sources = set()
        if source_ids and analysis:
            if all(self.reading.permissions(s, actor, pid)):
                sources = [row for row in analysis.sources if row.get("source_snapshot_id") in source_ids]
                listed_sources = {
                    row["source_snapshot_id"] for row in self.service._visible_sources(s, actor, pid, sources)
                }
            for batch in chunks(choices.values()):
                rows = s.execute(
                    select(Revision.id, Revision.entity_id, Artifact.snapshot_id)
                    .join(Artifact, Revision.artifact_id == Artifact.id)
                    .where(Revision.id.in_(batch), Revision.project_id == pid, Artifact.project_id == pid)
                )
                for rid, eid, sid in rows:
                    if sid in source_ids and choices.get(eid) == rid:
                        snapshots[sid].add(eid)
                        wanted.add(eid)
        candidates = {eid: choices[eid] for eid in wanted if eid in choices}
        visible = set(self.reading.visible_ids(s, actor, pid, candidates, scope=choices)) if candidates else set()
        for sid in listed_sources:
            snapshots.setdefault(sid, set())
        for sid, members in list(snapshots.items()):
            members.intersection_update(visible)
            if not members and sid not in listed_sources:
                del snapshots[sid]
        connections = {
            cid: set().union(*(snapshots.get(sid, ()) for sid in connector_snapshots[key]))
            for cid, key in connector_keys.items()
        }
        managed = (
            set(connector_keys) if connector_keys and self.service._can(s, actor, pid, "project:manage") else set()
        )
        return ModuleScope(visible, snapshots, managed, connections)

    @staticmethod
    def _membership(binding, context):
        direct = binding.entity_ids & context.entities
        sources = binding.source_snapshot_ids & context.snapshots.keys()
        managed = binding.connector_ids & context.managed_connectors
        expanded = set(direct)
        for sid in sources:
            expanded.update(context.snapshots[sid])
        for cid in binding.connector_ids:
            expanded.update(context.connector_entities.get(cid, ()))
        return {
            "entity_ids": sorted(direct),
            "source_snapshot_ids": sorted(sources),
            "connector_ids": sorted(managed),
            "expanded": expanded,
            "has_members": bool(binding.entity_ids or binding.source_snapshot_ids or binding.connector_ids),
            "visible": bool(expanded or sources or managed),
        }

    @staticmethod
    def dto(module, count=0, children=None):
        return {
            "id": module.id,
            "parent_id": module.parent_id,
            "key": module.key,
            "name": module.name,
            "description": module.description,
            "sort_order": module.sort_order,
            "row_version": module.row_version,
            "entity_count": count,
            "children": children or [],
        }

    def tree(self, actor, pid, analysis_set_id=None, release_id=None):
        with self.reading.db() as s:
            analysis, choices = self._baseline(s, actor, pid, analysis_set_id, release_id)
            return self._tree(s, actor, pid, analysis, choices)

    def _tree(self, s, actor, pid, analysis, choices):
        rows = list(
            s.scalars(
                select(BusinessModule)
                .where(BusinessModule.project_id == pid)
                .order_by(BusinessModule.sort_order, BusinessModule.name, BusinessModule.id)
            )
        )
        if not rows:
            return []
        bindings = self._bindings(s, (row.id for row in rows))
        context = self._context(s, actor, pid, analysis, choices, bindings.values())
        by_parent = defaultdict(list)
        for module in rows:
            by_parent[module.parent_id].append(module)

        def branch(parent_id):
            output = []
            for module in by_parent[parent_id]:
                members = self._membership(bindings[module.id], context)
                children = branch(module.id)
                if members["has_members"] and not members["visible"] and not children:
                    continue
                output.append(self.dto(module, len(members["expanded"]), children))
            return output

        return branch(None)

    def context(self, actor, pid, release_id):
        with self.reading.db() as s:
            analysis, choices = self._baseline(s, actor, pid, release_id=release_id)
            return self.selected_context(s, actor, pid, analysis, choices)

    def selected_context(self, s, actor, pid, analysis, choices):
        rows = []

        def append(nodes):
            for node in nodes:
                rows.append({key: value for key, value in node.items() if key != "children"})
                append(node["children"])

        append(self._tree(s, actor, pid, analysis, choices))
        return rows

    def create(self, actor, pid, payload):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            analysis, choices = self._baseline(s, actor, pid)
            self._parent(s, pid, None, payload.get("parent_id"))
            if payload.get("parent_id"):
                parent = self._module(s, pid, payload["parent_id"])
                bindings = self._bindings(s, [parent.id])
                context = self._context(s, actor, pid, analysis, choices, bindings.values())
                membership = self._membership(bindings[parent.id], context)
                if membership["has_members"] and not membership["visible"]:
                    fail("VKS_NOT_FOUND", "未找到业务模块", 404)
            if s.scalar(
                select(BusinessModule).where(BusinessModule.project_id == pid, BusinessModule.key == payload["key"])
            ):
                fail("VKS_STATE_CONFLICT", "模块 key 已存在", 409)
            module = BusinessModule(
                id=uid(),
                project_id=pid,
                key=payload["key"],
                name=payload["name"],
                parent_id=payload.get("parent_id"),
                description=payload.get("description", ""),
                sort_order=payload.get("sort_order", 0),
            )
            s.add(module)
            s.flush()
            self.service.audit(s, actor, pid, "module.create", module.id)
            return self.dto(module)

    def update(self, actor, pid, mid, payload, version):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            module = self._module(s, pid, mid)
            analysis, choices = self._baseline(s, actor, pid)
            ids = [mid]
            if payload.get("parent_id"):
                ids.append(self._module(s, pid, payload["parent_id"]).id)
            bindings = self._bindings(s, ids)
            context = self._context(s, actor, pid, analysis, choices, bindings.values())
            for binding in bindings.values():
                membership = self._membership(binding, context)
                if membership["has_members"] and not membership["visible"]:
                    fail("VKS_NOT_FOUND", "未找到业务模块", 404)
            self.service._version(module.row_version, version)
            self._parent(s, pid, mid, payload.get("parent_id", module.parent_id))
            for key in ("name", "description", "parent_id", "sort_order"):
                if key in payload:
                    setattr(module, key, payload[key])
            module.row_version += 1
            self.service.audit(s, actor, pid, "module.update", module.id)
            s.flush()
            return self.dto(module)

    def delete(self, actor, pid, mid, version):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            module = self._module(s, pid, mid)
            analysis, choices = self._baseline(s, actor, pid)
            bindings = self._bindings(s, [mid])
            context = self._context(s, actor, pid, analysis, choices, bindings.values())
            membership = self._membership(bindings[mid], context)
            if membership["has_members"] and not membership["visible"]:
                fail("VKS_NOT_FOUND", "未找到业务模块", 404)
            self.service._version(module.row_version, version)
            if s.scalar(select(BusinessModule).where(BusinessModule.parent_id == mid)):
                fail("VKS_STATE_CONFLICT", "请先移动或删除下级模块", 409)
            for model in (ModuleEntity, ModuleSource, ModuleConnector):
                for binding in s.scalars(select(model).where(model.module_id == mid)):
                    if (
                        isinstance(binding, ModuleEntity)
                        and binding.entity_id not in context.entities
                        or isinstance(binding, ModuleSource)
                        and binding.source_snapshot_id not in context.snapshots
                        or isinstance(binding, ModuleConnector)
                        and binding.connector_id not in context.managed_connectors
                    ):
                        fail("VKS_FORBIDDEN", "删除整个模块需要读取其所有归属对象", 403)
                    s.delete(binding)
            s.flush()
            s.delete(module)
            self.service.audit(s, actor, pid, "module.delete", mid)
            return {"deleted": True}

    def members(self, actor, pid, mid, analysis_set_id=None, release_id=None):
        with self.reading.db() as s:
            analysis, choices = self._baseline(s, actor, pid, analysis_set_id, release_id)
            module = self._module(s, pid, mid)
            bindings = self._bindings(s, [mid])
            context = self._context(s, actor, pid, analysis, choices, bindings.values())
            members = self._membership(bindings[mid], context)
            if members["has_members"] and not members["visible"]:
                fail("VKS_NOT_FOUND", "未找到业务模块", 404)
            return self._members_dto(s, actor, pid, module, choices, members)

    def _members_dto(self, s, actor, pid, module, choices, members):
        ids = members["expanded"]
        rows = self.reading.revision_rows(s, (choices[eid] for eid in ids))
        entities = [self.service.entity_dto(s, row, True) for row in rows]
        if any(row["type"] == "page" and row["metadata"].get("prototype_manifest") for row in entities):
            # Page anchors depend on visible actions in the whole baseline,
            # including actions which are not themselves module members.
            potential = s.scalars(select(Entity.id).where(Entity.project_id == pid, Entity.type == "action"))
            selected = {eid: choices[eid] for eid in potential if eid not in ids and eid in choices}
            visible = self.reading.visible_ids(s, actor, pid, selected, scope=choices)
            actions = [self.service.entity_dto(s, row, True) for row in self.reading.revision_rows(s, visible.values())]
            project_prototype_metadata(s, pid, [*entities, *actions])
        return {
            "module_id": module.id,
            "row_version": module.row_version,
            **{key: members[key] for key in ("entity_ids", "source_snapshot_ids", "connector_ids")},
            "entities": sorted(entities, key=lambda row: row["entity_id"]),
        }

    def set_members(self, actor, pid, mid, payload, version):
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            module = self._module(s, pid, mid)
            self.service._version(module.row_version, version)
            analysis, choices = self._baseline(s, actor, pid, payload.get("analysis_set_id"), payload.get("release_id"))
            bindings = self._bindings(s, [mid])
            requested_bindings = ModuleBindings.from_input(payload)
            context = self._context(s, actor, pid, analysis, choices, [bindings[mid], requested_bindings])
            before = self._membership(bindings[mid], context)
            if before["has_members"] and not before["visible"]:
                fail("VKS_NOT_FOUND", "未找到业务模块", 404)
            for model, requested, column, visible in (
                (ModuleEntity, requested_bindings.entity_ids, "entity_id", context.entities),
                (ModuleSource, requested_bindings.source_snapshot_ids, "source_snapshot_id", context.snapshots.keys()),
                (ModuleConnector, requested_bindings.connector_ids, "connector_id", context.managed_connectors),
            ):
                if requested - visible:
                    fail("VKS_NOT_FOUND", "绑定对象不属于当前可访问基线", 404)
                old = {getattr(row, column): row for row in s.scalars(select(model).where(model.module_id == mid))}
                # Replacing the visible subset must never delete bindings this
                # actor cannot see, including those outside this baseline.
                for identifier in (old.keys() & visible) - requested:
                    s.delete(old[identifier])
                for identifier in requested - old.keys():
                    s.add(model(module_id=mid, **{column: identifier}))
            module.row_version += 1
            self.service.audit(s, actor, pid, "module.members", mid)
            s.flush()
            after = self._membership(self._bindings(s, [mid])[mid], context)
            return self._members_dto(s, actor, pid, module, choices, after)

    def search(self, actor, pid, payload):
        return self.reading.search(actor, pid, payload)


class ModuleCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
    name: str = Field(min_length=1, max_length=160)
    parent_id: str | None = None
    description: str = Field(default="", max_length=8000)
    sort_order: int = 0


class ModuleUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=160)
    parent_id: str | None = None
    description: str | None = Field(default=None, max_length=8000)
    sort_order: int | None = None


class ModuleMembersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysis_set_id: str | None = None
    release_id: str | None = None
    entity_ids: list[str] = Field(default_factory=list, max_length=5000)
    source_snapshot_ids: list[str] = Field(default_factory=list, max_length=200)
    connector_ids: list[str] = Field(default_factory=list, max_length=200)


def install_modules(app, service, actor, envelope, API="/api/v1"):
    modules = ModuleService(service)
    actor_dependency = Depends(actor)

    @app.get(API + "/projects/{pid}/modules")
    def tree(
        pid: str,
        request: Request,
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        a=actor_dependency,
    ):
        return envelope(request, modules.tree(a, pid, analysis_set_id, release_id))

    @app.post(API + "/projects/{pid}/modules", status_code=201)
    def create(pid: str, payload: ModuleCreateInput, request: Request, a=actor_dependency):
        return envelope(request, modules.create(a, pid, payload.model_dump()))

    @app.patch(API + "/projects/{pid}/modules/{mid}")
    def update(
        pid: str,
        mid: str,
        payload: ModuleUpdateInput,
        request: Request,
        a=actor_dependency,
        if_match: str = Header(...),
    ):
        data = payload.model_dump(exclude_unset=True)
        if any(value is None for key, value in data.items() if key != "parent_id"):
            fail("VKS_INVALID_INPUT", "仅 parent_id 支持空值")
        return envelope(request, modules.update(a, pid, mid, data, if_match))

    @app.delete(API + "/projects/{pid}/modules/{mid}")
    def delete(pid: str, mid: str, request: Request, a=actor_dependency, if_match: str = Header(...)):
        return envelope(request, modules.delete(a, pid, mid, if_match))

    @app.get(API + "/projects/{pid}/modules/{mid}/members")
    def members(
        pid: str,
        mid: str,
        request: Request,
        analysis_set_id: str | None = None,
        release_id: str | None = None,
        a=actor_dependency,
    ):
        return envelope(request, modules.members(a, pid, mid, analysis_set_id, release_id))

    @app.put(API + "/projects/{pid}/modules/{mid}/members")
    def set_members(
        pid: str,
        mid: str,
        payload: ModuleMembersInput,
        request: Request,
        a=actor_dependency,
        if_match: str = Header(...),
    ):
        return envelope(request, modules.set_members(a, pid, mid, payload.model_dump(exclude_none=True), if_match))

    return modules
