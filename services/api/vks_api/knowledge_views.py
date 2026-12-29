"""Permission-filtered queries and saved view definitions over exact selections."""

import hashlib
import hmac
from collections import Counter, defaultdict
from copy import deepcopy
from functools import cmp_to_key
from typing import Annotated, Literal, NamedTuple, get_args

from fastapi import Depends, Header, Query, Request
from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import defer

from .owner_snapshot import snapshot_read
from .connector_source import ROOT as _CONNECTOR_ROOT  # noqa: F401 - add connector sources
from .document_reference_contracts import ContentStatus, ResolutionStatus
from .document_references import RESOLVER_VERSION, _draft_index_rows, _endpoint_visible, _index_data, _visible_reference
from .documents import DocumentService
from .knowledge_properties import (
    EffectiveProperty,
    Input,
    PropertySchema,
    PropertySchemaWrite,
    PropertyValue,
    _by_id,
    effective_properties,
    fail,
    fallback_property_values,
    normalize_value,
    read_property_schema,
    save_property_schema,
)
from .knowledge_workbench_contracts import Scope
from .knowledge_workbench_scope import resolve_scope
from .models import Artifact, Entity, Revision, Selection, now
from .prototype_contracts import PrototypeEnvelope
from .reading import ReadingService, chunks
from .service import Actor, DomainError, canonical, sha

# isort: split
from vks_connect.knowledge_filters import matches as _matches

Ref = Annotated[str, StringConstraints(min_length=1, max_length=96)]
FieldName = Annotated[str, StringConstraints(min_length=1, max_length=112)]
UnfilteredObject = Literal["document", "section"]
Limit = Annotated[int, Field(ge=1, le=100)]
Cursor = Annotated[str, StringConstraints(max_length=96)]
PageBytes = 110 * 1024
FieldValue = PropertyValue | None
SYSTEM_FIELDS = {
    "title": "text",
    "document_title": "text",
    "system.path": "text",
    "system.source": "text",
    "updated_at": "date_time",
    "body_updated_at": "date_time",
    "system.release": "text",
    "references.content_status": "multi_select",
    "references.resolution_status": "multi_select",
}
REFERENCE_VALUES = {
    "references.content_status": frozenset(get_args(ContentStatus)),
    "references.resolution_status": frozenset(get_args(ResolutionStatus)) - {"unavailable"},
}
REFERENCE_FIELDS = frozenset(REFERENCE_VALUES)
POLICY_OPS = {
    "text": {"eq", "ne", "contains"},
    "boolean": {"eq", "ne"},
    "number": {"eq", "ne", "range"},
    "date": {"eq", "ne", "range"},
    "date_time": {"eq", "ne", "range"},
    "select": {"eq", "ne"},
    "multi_select": {"contains_any", "contains_all"},
}
PRESENTATION_COLUMNS = ["title", "system.path", "props.module", "props.document_type", "updated_at"]


class FilterPredicate(Input):
    field: FieldName
    op: Literal["eq", "ne", "contains", "contains_any", "contains_all", "range", "exists", "missing"]
    value: FieldValue | list[int | float] = None


class AllLeafConditions(Input):
    children: list[FilterPredicate] = Field(alias="and", min_length=1, max_length=20)


class AnyLeafConditions(Input):
    children: list[FilterPredicate] = Field(alias="or", min_length=1, max_length=20)


FilterChild = FilterPredicate | AllLeafConditions | AnyLeafConditions


class AllConditions(Input):
    children: list[FilterChild] = Field(alias="and", max_length=20)


class AnyConditions(Input):
    children: list[FilterChild] = Field(alias="or", min_length=1, max_length=20)


FilterExpression = FilterPredicate | AllConditions | AnyConditions


class WorkspaceScope(Input):
    analysis_set_id: Ref | None = None
    release_id: Ref | None = None

    @model_validator(mode="after")
    def exact_scope(self):
        if bool(self.analysis_set_id) == bool(self.release_id):
            raise ValueError("必须明确选择一个工作草稿或保存版本")
        return self


class DynamicScope(Input):
    mode: Literal["dynamic"]


class FrozenScope(Input):
    mode: Literal["frozen"]
    release_id: Ref


class SortField(Input):
    field: FieldName
    direction: Literal["asc", "desc"] = "asc"


class ViewDefinition(Input):
    version: Literal[1] = 1
    scope: Annotated[DynamicScope | FrozenScope, Field(discriminator="mode")] = DynamicScope(mode="dynamic")
    object_kind: UnfilteredObject = "document"
    query: str = Field(default="", max_length=160)
    filter: FilterExpression = Field(default_factory=lambda: AllConditions(**{"and": []}))
    columns: list[FieldName] = Field(default_factory=lambda: list(PRESENTATION_COLUMNS), min_length=1, max_length=16)
    sort: list[SortField] = Field(default_factory=lambda: [SortField(field="title")], max_length=4)
    group_by: FieldName | None = None
    layout: Literal["table", "list"] = "table"


class ViewWrite(Input):
    operation: Literal["save"] = "save"
    view_id: Ref | None = None
    row_version: int | None = Field(default=None, ge=1)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    visibility: Literal["private", "project"] = "private"
    definition: ViewDefinition
    workspace: WorkspaceScope | None = None

    @model_validator(mode="after")
    def exact_version(self):
        if bool(self.view_id) != bool(self.row_version):
            raise ValueError("更新保存视图时须提供 view_id 和 row_version")
        return self


class ViewArchive(Input):
    row_version: int = Field(ge=1)


class SavedView(Input):
    view_id: str
    row_version: int
    name: str
    visibility: Literal["private", "project"]
    definition: ViewDefinition
    definition_sha256: str
    editable: bool
    archived: bool
    compatible: bool | None = None
    incompatibility: str | None = None
    updated_at: str


class SavedViewPage(Input):
    items: list[SavedView]
    next_cursor: str | None


class PropertyQuery(WorkspaceScope):
    definition: ViewDefinition = Field(default_factory=ViewDefinition)
    limit: Limit = 30
    cursor: Cursor | None = None
    facets: list[FieldName] = Field(default_factory=list, max_length=4)


class SavedViewQuery(WorkspaceScope):
    view_row_version: int = Field(ge=1)
    limit: Limit = 30
    cursor: Cursor | None = None
    facets: list[FieldName] = Field(default_factory=list, max_length=4)


class QueryItem(Input):
    document_id: str
    document_revision_id: str
    section_revision_id: str | None
    section_key: str | None
    title: str
    document_title: str
    path: str
    row_version: int
    values: dict[str, FieldValue]


class FacetValue(Input):
    value: FieldValue
    count: int


class QueryPage(Input):
    scope: Scope
    items: list[QueryItem]
    total: int
    next_cursor: str | None
    query_sha256: str
    property_schema: PropertySchema = Field(alias="schema")
    definition: ViewDefinition
    facets: dict[str, list[FacetValue]]
    groups: list[FacetValue]
    view_id: str | None = None
    view_row_version: int | None = None
    definition_sha256: str | None = None


class PropertyTarget(WorkspaceScope):
    document_id: Ref
    document_revision_id: Ref
    section_revision_id: Ref | None = None


class PropertyProjection(Input):
    scope: Scope
    document_id: str
    document_revision_id: str
    section_revision_id: str | None
    section_key: str | None
    row_version: int
    content_sha256: str
    property_schema: PropertySchema = Field(alias="schema")
    values: dict[str, EffectiveProperty]
    fallback_values: dict[str, PropertyValue]


def _output(row, actor):
    return {
        "view_id": row.id,
        "row_version": row.row_version,
        "name": row.name,
        "visibility": row.visibility,
        "definition": row.definition_json,
        "definition_sha256": sha(canonical(row.definition_json)),
        "editable": row.owner_id == actor.id,
        "archived": row.archived,
        "updated_at": row.updated_at,
    }


def _view(s, actor, pid, view_id, *, owner=False, archive=False):
    from .models import KnowledgeSavedView

    row = s.get(KnowledgeSavedView, view_id, with_for_update=owner)
    if (
        not row
        or row.project_id != pid
        or row.archived
        and not archive
        or (owner or row.visibility != "project")
        and row.owner_id != actor.id
    ):
        fail("找不到可访问的视图", code="VKS_TARGET_UNAVAILABLE", status=404)
    return row


def _field(schema, name, prop_by_id=None, prop_by_key=None):
    if name in SYSTEM_FIELDS:
        return name, SYSTEM_FIELDS[name], None
    if name.startswith("props."):
        prop_by_key = prop_by_key if prop_by_key is not None else {row["key"]: row for row in schema["properties"]}
        definition = prop_by_key.get(name[6:])
    else:
        prop_by_id = prop_by_id if prop_by_id is not None else _by_id(schema)
        definition = prop_by_id.get(name[9:]) if name.startswith("property:") else None
    if definition is None:
        fail("当前属性定义中没有该字段", field=name, code="VKS_VIEW_INCOMPATIBLE", status=409)
    return "property:" + definition["property_id"], definition["type"], definition


def _normalize_filter(schema, node):
    count = 0

    def visit(value, depth):
        nonlocal count
        if "and" in value or "or" in value:
            key = "and" if "and" in value else "or"
            if depth >= 2 or not value[key] and depth:
                fail("筛选最多允许两层条件组，内部条件组须包含条件")
            return {key: [visit(child, depth + 1) for child in value[key]]}
        count += 1
        if count > 20:
            fail("筛选最多允许 20 项条件")
        field, kind, definition = _field(schema, value["field"])
        op = value["op"]
        if op in {"exists", "missing"}:
            if "value" in value:
                fail("有值和无值条件不能附带比较值", field=field)
            return {"field": field, "op": op}
        if op not in POLICY_OPS[kind] or value.get("value") is None:
            fail("该字段不支持此筛选操作或缺少比较值", field=field)
        operand = value["value"]
        if kind == "date_time":
            # Compare calendar dates against ISO timestamps at day granularity.
            definition = {"property_id": field, "type": "date"}
        elif definition is None and kind == "text":
            definition = {"property_id": field, "type": "text"}
        if op == "range":
            if not isinstance(operand, list) or len(operand) != 2:
                fail("区间必须含有下限和上限", field=field)
            start, end = [normalize_value(definition, item, allow_retired=True) for item in operand]
            if start > end:
                fail("区间下限不能大于上限", field=field)
            operand = [start, end]
        elif definition is not None:
            operand = normalize_value(definition, operand, allow_retired=True)
        elif (
            not isinstance(operand, list)
            or not 1 <= len(operand) <= 32
            or any(not isinstance(item, str) or item not in REFERENCE_VALUES[field] for item in operand)
        ):
            fail("需要有效的引用状态选项", field=field)
        if op in {"contains_any", "contains_all"} and not operand:
            fail("至少选择一个比较选项", field=field)
        return {"field": field, "op": op, "value": operand}

    return visit(node, 0)


def _normalize(schema, definition):
    values = definition.model_dump(mode="json", by_alias=True, exclude={"filter"})
    raw_filter = definition.filter.model_dump(mode="json", by_alias=True, exclude_unset=True)
    values["query"] = values["query"].strip()
    values["filter"] = _normalize_filter(schema, raw_filter)
    values["columns"] = list(dict.fromkeys(_field(schema, field)[0] for field in values["columns"]))
    for item in values["sort"]:
        item["field"] = _field(schema, item["field"])[0]
    if len({item["field"] for item in values["sort"]}) != len(values["sort"]):
        fail("排序字段不能重复")
    if values["group_by"]:
        values["group_by"] = _field(schema, values["group_by"])[0]
    return values


def _view_scope(service, s, actor, pid, form, definition):
    if definition.scope.mode == "frozen":
        # The supplied workspace still needs to be a real authorized baseline.
        if form and form.get("release_id") != definition.scope.release_id:
            resolve_scope(service, s, actor, pid, form)
        return resolve_scope(service, s, actor, pid, {"release_id": definition.scope.release_id})
    if form:
        return resolve_scope(service, s, actor, pid, form)
    return None, None, None


def _schema_for_view(service, s, actor, pid, form, definition):
    analysis, release, scope = _view_scope(service, s, actor, pid, form, definition)
    return analysis, release, scope, read_property_schema(service, s, pid, release)


def save_view(service, actor, pid, form, key):
    from .models import KnowledgeSavedView

    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")
        values = form.model_dump(mode="json", by_alias=True, exclude_unset=True)

        def write():
            row = _view(s, actor, pid, form.view_id, owner=True) if form.view_id else None
            if row:
                service._version(row.row_version, form.row_version)
            context = form.workspace.model_dump(exclude_none=True) if form.workspace else None
            _, _, _, schema = _schema_for_view(service, s, actor, pid, context, form.definition)
            definition = _normalize(schema, form.definition)
            if row is None:
                row = KnowledgeSavedView(project_id=pid, owner_id=actor.id)
                s.add(row)
            row.name = form.name
            row.visibility = form.visibility
            row.definition_json = definition
            row.updated_at = now()
            s.flush()
            service.audit(s, actor, pid, "knowledge.saved_view.save", row.id)
            return _output(row, actor)

        result = service.idem(s, actor, pid, "knowledge.saved_view.save", key, values, write)
        _view(s, actor, pid, result["view_id"], owner=True, archive=True)
        definition = ViewDefinition.model_validate(result["definition"])
        if definition.scope.mode == "frozen":
            _view_scope(service, s, actor, pid, None, definition)
        return result


def archive_view(service, actor, pid, view_id, row_version, key):
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")
        _view(s, actor, pid, view_id, owner=True, archive=True)

        def write():
            row = _view(s, actor, pid, view_id, owner=True)
            service._version(row.row_version, row_version)
            row.archived = True
            row.updated_at = now()
            s.flush()
            service.audit(s, actor, pid, "knowledge.saved_view.archive", row.id)
            return _output(row, actor)

        return service.idem(
            s, actor, pid, "knowledge.saved_view.archive", key, {"view_id": view_id, "row_version": row_version}, write
        )


def freeze_saved_views(service, s, actor, pid, release_id, requested, property_schema):
    output, seen = [], set()
    for ref in requested or []:
        view_id, row_version = ref["view_id"], ref["row_version"]
        if view_id in seen:
            fail("请求中包含重复的保存视图")
        seen.add(view_id)
        row = _view(s, actor, pid, view_id)
        service._version(row.row_version, row_version)
        definition = ViewDefinition.model_validate(row.definition_json)
        if definition.scope.mode == "dynamic":
            definition = definition.model_copy(update={"scope": FrozenScope(mode="frozen", release_id=release_id)})
            schema = property_schema
        else:
            _, _, _, schema = _schema_for_view(service, s, actor, pid, None, definition)
        frozen_definition = _normalize(schema, definition)
        # Personal definitions must stay visible only to their owner, even in a shared manifest.
        output.append(
            dict(
                _output(row, actor),
                definition=frozen_definition,
                definition_sha256=sha(canonical(frozen_definition)),
                owner_id=row.owner_id,
            )
        )
    return output


def _frozen_views(reading, s, actor, release):
    if release:
        # A fixed scope exposes only snapshotted definitions selected when saved.
        rows = reading.index(s, release).knowledge_saved_views
        return [
            {key: deepcopy(val) for key, val in dict(row, editable=False).items() if key != "owner_id"}
            for row in rows
            if row["visibility"] == "project" or row.get("owner_id") == actor.id
        ]

    return []


def _visible_views(reading, s, actor, pid, release):
    from .models import KnowledgeSavedView

    views = [
        _output(row, actor)
        for row in s.scalars(
            select(KnowledgeSavedView).where(
                KnowledgeSavedView.project_id == pid,
                ~KnowledgeSavedView.archived,
                (KnowledgeSavedView.owner_id == actor.id) | (KnowledgeSavedView.visibility == "project"),
            )
        )
    ]
    snapshots = _frozen_views(reading, s, actor, release)
    # Explicitly frozen revisions remain readable even if their live view was
    # changed or archived. A live dynamic view can also be applied to this scope.
    frozen_keys = {(row["view_id"], row["row_version"]) for row in snapshots}
    return snapshots + [row for row in views if (row["view_id"], row["row_version"]) not in frozen_keys]


def _cursor(service, cursor_key, binding, offset):
    # The service instance key and permission-filtered set produce an opaque cursor.
    payload = canonical({"key": cursor_key, "binding": binding, "offset": offset}).encode()
    return hmac.new(service.bootstrap_token.encode(), payload, hashlib.sha256).hexdigest()


def _page_offset(service, cursor_key, binding, cursor, length):
    if cursor is None:
        return 0
    try:
        raw_offset, signature = cursor.split(".", 1)
        offset = int(raw_offset)
    except ValueError:
        offset = -1
        signature = ""
    if not 0 < offset < length or not signature.isascii() or not hmac.compare_digest(
        signature, _cursor(service, cursor_key, binding, offset)
    ):
        fail("分页所依据的筛选或版本已变化，请从第一页读取", code="VKS_CURSOR_STALE", status=409)
    return offset


def _next(service, cursor_key, binding, offset, length):
    return f"{offset}.{_cursor(service, cursor_key, binding, offset)}" if offset < length else None


def list_views(service, actor, pid, form, *, limit=50, cursor=None):
    reading = ReadingService(service)
    with reading.db() as s:
        _, release, scope = resolve_scope(service, s, actor, pid, form)
        rows = _visible_views(reading, s, actor, pid, release)
        rows.sort(key=lambda item: (item["name"].casefold(), item["view_id"]))
        binding = [
            scope,
            actor.id,
            read_property_schema(service, s, pid, release)["sha256"],
            [(row["view_id"], row["row_version"]) for row in rows],
        ]
        offset = _page_offset(service, "list-views", binding, cursor, len(rows))
        schemas = {}

        def compatible(row):
            definition = ViewDefinition.model_validate(row["definition"])
            key = definition.scope.release_id if definition.scope.mode == "frozen" else None
            try:
                if key not in schemas:
                    schemas[key] = _schema_for_view(service, s, actor, pid, form, definition)[-1]
                _normalize(schemas[key], definition)
            except DomainError as error:
                return dict(row, compatible=False, incompatibility=error.message)
            return dict(row, compatible=True, incompatibility=None)

        end = offset + limit
        return {
            "items": [compatible(row) for row in rows[offset:end]],
            "next_cursor": _next(service, "list-views", binding, end, len(rows)),
        }


class _DocumentIdentity(NamedTuple):
    id: str


class _DocumentHeader(NamedTuple):
    id: str
    name: str
    created_at: str
    list_path: str
    list_source: str | None
    list_updated: str
    metadata_json: dict


def _document_headers(service, s, actor, analysis):
    """Full-access SQLite draft only. Keep bodies and large reference sidecars out of the list."""
    from sqlalchemy import func, type_coerce
    from .read_projections import generation, owner

    pid = analysis.project_id
    reader = ReadingService(service)
    stamp = generation(s, pid, material=True)
    if not (stamp and service.projections.enabled and owner(service, actor) and all(reader.permissions(s, actor, pid))):
        return None

    def load():
        query = reader._owned_revisions(pid).add_columns(
            Revision.name, Revision.created_at, Revision.artifact_id, Artifact.relative_path, Artifact.created_at,
            Entity.stable_key, Revision.locator,
            type_coerce(func.json_remove(Revision.metadata_json, "$.reference_sidecar", "$.reference_native_anchors",
                                         "$.document_embeds", "$.section_revision_ids", "$.knowledge_properties.sections"),
                        Revision.metadata_json.type),
        ).join(Selection, Selection.entity_revision_id == Revision.id).where(
            Selection.analysis_set_id == analysis.id, Selection.entity_id == Entity.id, Entity.type == "document",
        )
        headers = []
        for rid, eid, name, created, artifact, path, modified, stable, locator, meta in s.execute(
            query.execution_options(yield_per=32)
        ):
            props = meta.get("knowledge_properties") or {}
            headers.append([rid, eid, name, created, path, modified if artifact else created,
                            meta.get("material_path") or locator.get("relative_path") or locator.get("path")
                            or (path if artifact else stable), meta.get("row_version", 1),
                            props.get("document", {}), props.get("imported", {}).get("document", {})])
        return headers

    key = [actor.id, sorted(actor.scopes), pid, analysis.id, analysis.selection_version, stamp,
           s.info["vks_source_token"]]
    headers = service.projections.read("library-headers", key, load)
    return {rid: (_DocumentIdentity(eid), _DocumentHeader(
        id=rid, name=name, created_at=created, list_path=path, list_source=source, list_updated=modified,
        metadata_json={"row_version": version,
                       "knowledge_properties": {"document": props, "imported": {"document": imported}}},
    )) for rid, eid, name, created, source, modified, path, version, props, imported in headers}


def _selected_rows(service, s, actor, pid, analysis, release, *, sections):
    if not sections and not release and (headers := _document_headers(service, s, actor, analysis)) is not None:
        return headers, {}
    reading = ReadingService(service)
    kinds = ("document", "section") if sections else ("document",)
    stmt = (
        select(Entity, Revision)
        .join(Revision, Revision.entity_id == Entity.id)
        .options(defer(Revision.content))
        .where(Entity.project_id == pid, Revision.project_id == pid, Entity.type.in_(kinds))
    )
    if not release:
        candidates = s.execute(
            stmt.join(Selection, Selection.entity_revision_id == Revision.id).where(
                Selection.analysis_set_id == analysis.id,
                Selection.entity_id == Entity.id,
            )
        ).all()
        choices = {item.id: row.id for item, row in candidates}
    else:
        choices, _ = reading.selections(s, analysis, release)
        candidates = [
            (item, row)
            for batch in chunks(choices)
            for item, row in s.execute(
                stmt.where(Entity.id.in_(batch), Revision.id.in_([choices[eid] for eid in batch]))
            )
            if choices.get(item.id) == row.id
        ]
    reading.preload(s, [row for _, row in candidates])
    documents, chapters = {}, {}
    for item, row in candidates:
        if service._visible_revision(s, actor, pid, row):
            (documents if item.type == "document" else chapters)[row.id] = (item, row)
    return documents, chapters


def _chapters(s, analysis, entity, document, selected):
    ids = document.metadata_json.get("section_revision_ids")
    if ids is None:
        try:
            ids = [row.id for row in DocumentService._sections(s, entity, document, analysis.id)]
        except DomainError as error:
            if error.code != "VKS_DOCUMENT_SECTIONS_UNRESOLVED":
                raise
            return []
    if not isinstance(ids, list) or not all(isinstance(rid, str) for rid in ids) or len(ids) != len(set(ids)):
        return []
    return [
        (section, row)
        for section, row in (selected[rid] for rid in ids if rid in selected)
        if row.metadata_json.get("document_key") == entity.stable_key and row.artifact_id == document.artifact_id
    ]


def _property_target(service, s, actor, pid, form):
    from .document_references import body_hash

    values = form.model_dump(exclude_none=True)
    analysis, release, scope = resolve_scope(service, s, actor, pid, values)
    reader = ReadingService(service)
    choices = reader.index(s, release).selections if release else None

    def selected(revision, identity):
        if choices is not None:
            return choices.get(identity) == revision
        row = s.get(Selection, (analysis.id, identity))
        return row is not None and row.entity_revision_id == revision

    stmt = (
        select(Entity, Revision)
        .join(Revision, Revision.entity_id == Entity.id)
        .options(defer(Revision.content))
        .where(Entity.project_id == pid, Revision.project_id == pid)
    )
    candidate = s.execute(
        stmt.where(
            Entity.type == "document",
            Entity.id == form.document_id,
            Revision.id == form.document_revision_id,
        )
    ).first()
    if (
        not candidate
        or not selected(form.document_revision_id, form.document_id)
        or not service._visible_revision(
            s,
            actor,
            pid,
            candidate[1],
        )
    ):
        fail("找不到可访问的文档修订", code="VKS_TARGET_UNAVAILABLE", status=404)
    entity, row = candidate
    section_key = None
    if sid := form.section_revision_id:
        child = s.execute(stmt.where(Entity.type == "section", Revision.id == sid)).first()
        if (
            not child
            or not selected(sid, child[0].id)
            or not service._visible_revision(
                s,
                actor,
                pid,
                child[1],
            )
            or sid not in DocumentService.section_members(s, entity, row, {sid})
        ):
            fail("找不到该文档内可访问的章节修订", code="VKS_TARGET_UNAVAILABLE", status=404)
        section_key = child[0].stable_key
    schema = read_property_schema(service, s, pid, release)
    return {
        "scope": scope,
        "document_id": form.document_id,
        "document_revision_id": row.id,
        "section_revision_id": form.section_revision_id,
        "section_key": section_key,
        "row_version": row.metadata_json.get("row_version", 1),
        "content_sha256": body_hash(row),
        "schema": schema,
        "values": effective_properties(row, schema, section_key),
        "fallback_values": fallback_property_values(row, schema, section_key),
    }


def _used_fields(node):
    if "field" in node:
        return {node["field"]}
    children = node.get("and", node.get("or", ()))
    return set().union(*(_used_fields(child) for child in children))


def _reference_statuses(visible, rows, details):
    result = defaultdict(lambda: defaultdict(set))
    for row in rows:
        if row["excluded"] or not _endpoint_visible(row["source"], visible):
            continue
        projected = _visible_reference(row, visible, details.get(row["id"]))
        if projected is None or projected["resolution_status"] == "unavailable":
            continue
        for rid in (row["source"]["document_revision_id"], row["source"]["section_revision_id"]):
            if rid is not None:
                result[rid]["references.content_status"].add(projected["content_status"])
                result[rid]["references.resolution_status"].add(projected["resolution_status"])
    return result


def _references(service, s, actor, analysis, release, visible, documents, *, ids_only):
    from .read_projections import generation as read_generation, owner

    def include_sections():
        if ids_only:
            visible.update(s.scalars(
                ReadingService._owned_revisions(analysis.project_id)
                .join(Selection, Selection.entity_revision_id == Revision.id)
                .where(Selection.analysis_set_id == analysis.id, Selection.entity_id == Entity.id,
                       Entity.type == "section")
            ))

    cache = service.projections
    if ids_only and cache.enabled and owner(service, actor) and s.bind.dialect.name == "sqlite":
        # Validate the header, fingerprint and real row count even on a hit.
        # The row token also covers payload edits that leave the count intact.
        _, generation, _, _ = _index_data(service, s, analysis, None, metadata_only=True)
        if generation is None:
            return {}, None
        # Only the full-access owner reaches this path. The project generation
        # covers selection and ownership changes. The corpus token also covers
        # an implicit REPLACE of an existing identity from another project.
        stamp = read_generation(s, analysis.project_id, material=True)
        token, corpus = s.execute(text("""
            SELECT (SELECT token FROM read_generation WHERE project='@reference-rows'),
                   (SELECT token FROM read_generation WHERE project='@mapped-corpus')
        """)).one()
        key = None
        if stamp and token and corpus:
            key = [RESOLVER_VERSION, actor.id, sorted(actor.scopes), analysis.project_id, analysis.id,
                   generation, token, stamp, corpus, s.info["vks_source_token"], sha(canonical(sorted(documents)))]

        def compute():
            include_sections()
            statuses = _reference_statuses(visible, *_draft_index_rows(s, analysis.id))
            return {rid: {field: sorted(values) for field, values in fields.items()}
                    for rid, fields in statuses.items() if rid in documents}

        return cache.read("document-statuses", key, compute), generation
    include_sections()
    _, generation, rows, details = _index_data(service, s, analysis, release)
    return _reference_statuses(visible, rows, details), generation


def _system_values(s, document, section, refs, release):
    entity, row = document
    if isinstance(row, _DocumentHeader):
        path, source, modified = row.list_path, row.list_source, row.list_updated
    else:
        relative_path = (
            row.metadata_json.get("material_path") or row.locator.get("relative_path") or row.locator.get("path")
        )
        artifact = s.get(Artifact, row.artifact_id) if row.artifact_id else None
        path = relative_path or (artifact.relative_path if artifact else entity.stable_key)
        source = artifact.relative_path if artifact else None
        modified = artifact.created_at if artifact else row.created_at
    section_row = section[1] if section else None
    revision = section_row or row
    return {
        "title": revision.name,
        "document_title": row.name,
        "system.path": path,
        "system.source": source,
        "updated_at": revision.created_at,
        "body_updated_at": modified if source is not None else revision.created_at,
        "system.release": release.release_no if release else None,
        **{key: sorted(values) for key, values in refs.get(revision.id, {}).items()},
    }


def _project_matches(service, s, actor, pid, analysis, release, definition, schema, facet_names, *, children=False):
    predicates = _used_fields(definition["filter"])
    required_fields = predicates | set(definition["columns"]) | {item["field"] for item in definition["sort"]}
    required_fields.update(facet_names)
    if definition["group_by"]:
        required_fields.add(definition["group_by"])
    needs_refs = bool(required_fields & REFERENCE_FIELDS)
    with_sections = definition["object_kind"] == "section"
    # A document list needs chapter IDs for reference visibility, not
    # thousands of ORM rows with locators, metadata and provenance. The
    # ownership join is sufficient only for full source and trace access.
    reader = ReadingService(service)
    ids_only = (needs_refs and not (release or with_sections or children) and s.info.get("vks_read_only")
                and all(reader.permissions(s, actor, pid)))
    documents, sections = _selected_rows(
        service, s, actor, pid, analysis, release,
        sections=with_sections or children or (needs_refs and not ids_only),
    )
    refs, generation = {}, None
    if needs_refs:
        visible = documents.keys() | sections.keys()
        refs, generation = _references(service, s, actor, analysis, release, visible, documents, ids_only=ids_only)
    query = definition["query"].casefold()
    results, child_revisions = [], {}
    resolve_properties = (query or any(field.startswith("property:") for field in required_fields)) and bool(
        schema["properties"]
    )
    for document in documents.values():
        entity, row = document
        selected = _chapters(s, analysis, entity, row, sections) if with_sections or children else ()
        if children:
            child_revisions[row.id] = tuple(child.id for _, child in selected)
        for section in selected if with_sections else (None,):
            fields = _system_values(s, document, section, refs, release)
            key = section[0].stable_key if section else None
            properties = effective_properties(row, schema, key) if resolve_properties else {}
            fields.update({"property:" + k: v["value"] for k, v in properties.items() if v["value"] is not None})
            if query:
                aliases = properties.get("prop_aliases", {}).get("value") or []
                if not any(
                    query in item.casefold()
                    for item in (fields["title"], fields["document_title"], fields["system.path"], *aliases)
                ):
                    continue
            if not _matches(fields, definition["filter"]):
                continue
            results.append(
                {
                    "document_id": entity.id,
                    "document_revision_id": row.id,
                    "section_revision_id": section[1].id if section else None,
                    "section_key": key,
                    "title": fields["title"],
                    "document_title": fields["document_title"],
                    "path": fields["system.path"],
                    "row_version": row.metadata_json.get("row_version", 1),
                    "values": {name: fields.get(name) for name in required_fields},
                }
            )
    return results, child_revisions, generation


def _saved_for_scope(reading, s, actor, pid, view_id, row_version, release):
    if release is not None:
        snapshots = _frozen_views(reading, s, actor, release)
        row = next(
            (item for item in snapshots if item["view_id"] == view_id and item["row_version"] == row_version), None
        )
        if row:
            return row
    row = _view(s, actor, pid, view_id)
    if row is None:
        fail("找不到可访问的视图", code="VKS_TARGET_UNAVAILABLE", status=404)
    return _output(row, actor)


def _query_inputs(service, s, actor, pid, form, view_id=None, view_row_version=None, definition=None):
    saved = None
    if view_id:
        _, current_release, _ = resolve_scope(service, s, actor, pid, form)
        saved = _saved_for_scope(ReadingService(service), s, actor, pid, view_id, view_row_version, current_release)
        service._version(saved["row_version"], view_row_version)
        definition = ViewDefinition.model_validate(saved["definition"])
    if not definition:
        fail("缺少查询定义")
    analysis, release, scope, schema = _schema_for_view(service, s, actor, pid, form, definition)
    if not schema["available"] and saved is None and "columns" not in definition.model_fields_set:
        definition = definition.model_copy(update={"columns": ["title", "system.path", "updated_at"]})
    return analysis, release, scope, schema, _normalize(schema, definition), saved


def _identity(item):
    return item["document_revision_id"], item["section_revision_id"] or ""


def _sort_value(value):
    if isinstance(value, str):
        return value.casefold()
    if isinstance(value, list):
        return tuple(_sort_value(item) for item in value)
    return value


def _order(rows, definition):
    sort = definition["sort"]

    def compare(left, right):
        for item in sort:
            a, b = left["values"][item["field"]], right["values"][item["field"]]
            if a is None or b is None:
                if a is not b:
                    return 1 if a is None else -1
                continue
            a, b = _sort_value(a), _sort_value(b)
            if a != b:
                return (1 if a > b else -1) * (1 if item["direction"] == "asc" else -1)
        a, b = _identity(left), _identity(right)
        return (a > b) - (a < b)

    return sorted(rows, key=cmp_to_key(compare))


def _counts(rows, name, *, split=True):
    values = Counter()
    for row in rows:
        value = row["values"][name]
        if split and isinstance(value, list) and value:
            values.update(set(value))
        else:
            values.update([tuple(value) if isinstance(value, list) else value])
    return [
        {"value": list(value) if isinstance(value, tuple) else value, "count": count}
        for value, count in sorted(values.items(), key=lambda item: (-item[1], repr(item[0])))[:16]
    ]


def query_views(service, actor, pid, form, *, view_id=None):
    with ReadingService(service).db() as s:
        values = form.model_dump(exclude_none=True)
        analysis, release, scope, schema, definition, saved = _query_inputs(
            service,
            s,
            actor,
            pid,
            values,
            view_id=view_id,
            view_row_version=values.get("view_row_version"),
            definition=form.definition if view_id is None else None,
        )
        facets = [_field(schema, name)[0] for name in form.facets]
        rows, _, generation = _project_matches(service, s, actor, pid, analysis, release, definition, schema, facets)
        if generation is not None:
            scope = {**scope, "generation": generation}
        rows = _order(rows, definition)
        digest = sha(
            canonical(
                {
                    "definition": definition,
                    "schema": schema["sha256"],
                    "facets": facets,
                    "view": (saved["view_id"], saved["row_version"]) if saved else None,
                    "resolver": 1,
                }
            )
        )
        binding = [scope, actor.id, digest, sha(canonical(rows))]
        offset = _page_offset(service, "property-query", binding, form.cursor, len(rows))
        group = definition["group_by"]
        shown = set(definition["columns"]) | ({group} if group else set())
        items, used = [], 0
        for row in rows[offset : offset + form.limit]:
            item = dict(row, values={key: value for key, value in row["values"].items() if key in shown})
            size = len(canonical(item).encode()) + 1
            if used + size > PageBytes:
                if not items:
                    fail("查询列内容超过单页预算，请减少列", code="VKS_LIMIT_EXCEEDED", status=413)
                break
            items.append(item)
            used += size
        return {
            "scope": scope,
            "schema": schema,
            "definition": definition,
            "items": items,
            "total": len(rows),
            "next_cursor": _next(service, "property-query", binding, offset + len(items), len(rows)),
            "query_sha256": digest,
            "facets": {name: _counts(rows, name) for name in facets},
            "groups": _counts(rows, group, split=False) if group else [],
            **(
                {
                    "view_id": saved["view_id"],
                    "view_row_version": saved["row_version"],
                    "definition_sha256": saved["definition_sha256"],
                }
                if saved
                else {}
            ),
        }


def resolve_view_selection(service, s, actor, pid, form):
    """Return exact, readable document and section revisions for view-scoped downstream work."""
    view_id, row_version = form.get("view_id"), form.get("view_row_version")
    if bool(view_id) != bool(row_version):
        fail("使用已保存视图时需要 view_id 和 view_row_version")
    supplemental = form.get("property_filter")
    if supplemental is not None and hasattr(supplemental, "model_dump"):
        supplemental = supplemental.model_dump(mode="json", by_alias=True, exclude_unset=True)
    definition = None
    if not view_id:
        definition = ViewDefinition(
            object_kind=form.get("object_kind", "document"),
            columns=["title"],
            sort=[],
            **({"filter": supplemental} if supplemental is not None else {}),
        )
    analysis, release, scope, schema, definition, saved = _query_inputs(
        service,
        s,
        actor,
        pid,
        form,
        view_id,
        row_version,
        definition,
    )
    if supplemental is not None and saved:
        supplemental = _normalize_filter(schema, supplemental)
        definition["filter"] = {"and": [definition["filter"], supplemental]}
    rows, children, generation = _project_matches(
        service,
        s,
        actor,
        pid,
        analysis,
        release,
        definition,
        schema,
        (),
        children=definition["object_kind"] == "document",
    )
    if generation is not None:
        scope = {**scope, "generation": generation}
    docs = tuple(sorted({item["document_revision_id"] for item in rows}))
    sections = tuple(
        sorted(
            {item["section_revision_id"] for item in rows} - {None}
            if definition["object_kind"] == "section"
            else {rid for doc in docs for rid in children[doc]}
        )
    )
    fingerprint = sha(
        canonical(
            {
                "scope": scope,
                "schema": schema["sha256"],
                "definition": definition,
                "view": (saved["view_id"], saved["row_version"], saved["definition_sha256"]) if saved else None,
                "documents": docs,
                "sections": sections,
            }
        )
    )
    return scope, docs, sections, fingerprint


def install_knowledge_property_routes(app, service, actor, envelope):
    prefix = "/api/v4/projects/{pid}/knowledge"
    actor_dependency = Depends(actor)

    @app.get(prefix + "/schema", response_model=PrototypeEnvelope[PropertySchema])
    def get_schema(
        pid: str,
        request: Request,
        a: Annotated[Actor, actor_dependency],
        analysis_set_id: Annotated[Ref | None, Query()] = None,
        release_id: Annotated[Ref | None, Query()] = None,
    ):
        with ReadingService(service).db() as s:
            _, release, _ = resolve_scope(
                service,
                s,
                a,
                pid,
                {
                    "analysis_set_id": analysis_set_id,
                    "release_id": release_id,
                },
            )
            return envelope(request, read_property_schema(service, s, pid, release))

    @app.put(prefix + "/schema", response_model=PrototypeEnvelope[PropertySchema])
    def put_schema(
        pid: str,
        form: PropertySchemaWrite,
        request: Request,
        a: Annotated[Actor, actor_dependency],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return envelope(request, save_property_schema(service, a, pid, form, idempotency_key))

    @app.post(prefix + "/properties", response_model=PrototypeEnvelope[PropertyProjection])
    def get_properties(pid: str, form: PropertyTarget, request: Request, a: Annotated[Actor, actor_dependency]):
        with ReadingService(service).db() as s:
            return envelope(request, _property_target(service, s, a, pid, form))

    @app.get(prefix + "/views", response_model=PrototypeEnvelope[SavedViewPage], response_model_exclude_unset=True)
    @snapshot_read
    def get_views(
        pid: str,
        request: Request,
        a: Annotated[Actor, actor_dependency],
        analysis_set_id: Annotated[Ref | None, Query()] = None,
        release_id: Annotated[Ref | None, Query()] = None,
        limit: Annotated[Limit, Query()] = 50,
        cursor: Annotated[Cursor | None, Query()] = None,
    ):
        data = list_views(
            service, a, pid, {"analysis_set_id": analysis_set_id, "release_id": release_id}, limit=limit, cursor=cursor
        )
        return envelope(request, data)

    @app.post(prefix + "/views", response_model=PrototypeEnvelope[SavedView], response_model_exclude_unset=True)
    def write_view(
        pid: str,
        form: ViewWrite,
        request: Request,
        a: Annotated[Actor, actor_dependency],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return envelope(request, save_view(service, a, pid, form, idempotency_key))

    @app.post(
        prefix + "/views/{view_id}/archive",
        response_model=PrototypeEnvelope[SavedView],
        response_model_exclude_unset=True,
    )
    def hide_view(
        pid: str,
        view_id: Ref,
        form: ViewArchive,
        request: Request,
        a: Annotated[Actor, actor_dependency],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return envelope(request, archive_view(service, a, pid, view_id, form.row_version, idempotency_key))

    @app.post(
        prefix + "/views/{view_id}/query",
        response_model=PrototypeEnvelope[QueryPage],
        response_model_exclude_unset=True,
    )
    def run_view(
        pid: str,
        view_id: Ref,
        form: SavedViewQuery,
        request: Request,
        a: Annotated[Actor, actor_dependency],
    ):
        return envelope(request, query_views(service, a, pid, form, view_id=view_id))

    @app.post(prefix + "/query", response_model=PrototypeEnvelope[QueryPage], response_model_exclude_unset=True)
    def run_query(pid: str, form: PropertyQuery, request: Request, a: Annotated[Actor, actor_dependency]):
        return envelope(request, query_views(service, a, pid, form))
