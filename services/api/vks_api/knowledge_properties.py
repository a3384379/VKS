"""Versioned project definitions and immutable document property sidecars."""

from __future__ import annotations

import re
from datetime import date
from math import isfinite
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select

from packages.analyzers.markdown_frontmatter import frontmatter_bounds

from .models import Entity, Project, Revision, now
from .service import DomainError, canonical, sha

MAX_PROPERTIES = 64
MAX_SAFE_NUMBER = 2**53 - 1
PropertyKind = Literal["text", "number", "date", "boolean", "select", "multi_select"]
PropertyValue = str | bool | int | float | list[str]
StableID = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")]
PropertyKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
MAX_TEXT_LIST = 32
FREE_TEXT_PROPERTIES = {"prop_services", "prop_aliases", "prop_tags"}
BUILTIN_FIELDS = (
    ("module", "业务模块", "text"),
    ("document_type", "资料类型", "text"),
    ("services", "服务", "multi_select"),
    ("aliases", "别名", "multi_select"),
    ("tags", "标签", "multi_select"),
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PropertyOption(Input):
    option_id: StableID
    label: Label
    retired: bool = False


class PropertyDefinition(Input):
    property_id: StableID
    key: PropertyKey
    label: Label
    type: PropertyKind
    inherit_to_sections: bool = True
    options: list[PropertyOption] = Field(default_factory=list, max_length=100)
    retired: bool = False


class PropertySchemaWrite(Input):
    expected_schema_version: int = Field(ge=1)
    properties: list[PropertyDefinition] = Field(max_length=MAX_PROPERTIES)


class PropertySchema(Input):
    schema_version: int
    sha256: str | None
    properties: list[PropertyDefinition]
    available: bool


class PropertyPatch(Input):
    section_key: str | None = Field(default=None, min_length=1, max_length=1000)
    property_id: StableID
    op: Literal["set", "unset_override", "block_inheritance"]
    value: PropertyValue | None = None

    @model_validator(mode="after")
    def validate_value(self):
        if self.op == "set" and self.value is None:
            raise ValueError("设置属性时需要提供值")
        if self.op != "set" and "value" in self.model_fields_set:
            raise ValueError("恢复或屏蔽继承时不能提供值")
        return self


class EffectiveProperty(Input):
    value: PropertyValue | None = None
    origin: Literal["source", "document", "section", "blocked"]
    inherited: bool = False


def fail(message, *, field=None, code="VKS_INVALID_INPUT", status=422):
    details = {"field": field} if field is not None else None
    raise DomainError(code, message, status, details)


def _schema(version, properties):
    return {
        "schema_version": version,
        "properties": properties,
        "sha256": sha(canonical({"properties": properties})),
        "available": True,
    }


def _builtin_schema():
    properties = [
        PropertyDefinition(property_id="prop_" + key, key=key, label=label, type=kind).model_dump(mode="json")
        for key, label, kind in BUILTIN_FIELDS
    ]
    return _schema(1, properties)


def _current_record(s, pid):
    from .models import KnowledgePropertySchema

    return s.scalar(
        select(KnowledgePropertySchema)
        .where(KnowledgePropertySchema.project_id == pid)
        .order_by(KnowledgePropertySchema.schema_version.desc())
        .limit(1)
    )


def freeze_property_schema(s, pid):
    row = _current_record(s, pid)
    if row is None:
        return _builtin_schema()
    output = _schema(row.schema_version, row.definitions_json)
    if output["sha256"] != row.sha256:
        fail("属性定义摘要不匹配", code="VKS_INTEGRITY_ERROR", status=409)
    return output


def property_schema_version(s, pid):
    row = _current_record(s, pid)
    return row.schema_version if row else 1


def read_property_schema(service, s, pid, release):
    if release is None:
        return freeze_property_schema(s, pid)
    from .reading import ReadingService

    # Read the schema from the verified frozen index. Loading the ORM manifest
    # here would decode the complete reference catalog again on each query.
    data = ReadingService(service).index(s, release).knowledge_property_schema
    if data is None:
        return {"schema_version": 0, "properties": [], "available": False, "sha256": None}
    try:
        schema = PropertySchema.model_validate(data)
    except ValueError as error:
        raise DomainError("VKS_INTEGRITY_ERROR", "保存版属性定义格式无效", 409) from error
    if not schema.available or _schema(schema.schema_version, data["properties"]) != data:
        fail("保存版属性定义摘要不匹配", code="VKS_INTEGRITY_ERROR", status=409)
    return schema.model_dump(mode="json")


def _by_id(schema):
    return {item["property_id"]: item for item in schema["properties"]}


def _validate_schema(properties, previous):
    if len(properties) > MAX_PROPERTIES:
        fail(f"项目最多可定义 {MAX_PROPERTIES} 个属性", field="properties")
    prior = _by_id(previous)
    proposed = {item["property_id"]: item for item in properties}
    if len(proposed) != len(properties) or len({item["key"] for item in properties}) != len(properties):
        fail("属性 ID 或键重复", field="properties")
    if set(prior) - set(proposed):
        fail("需要保留已定义的属性。停止使用时，请归档该属性", field="properties")
    for field, item in proposed.items():
        old = prior.get(field)
        if old and (old["key"] != item["key"] or old["type"] != item["type"]):
            fail("已定义属性的键与类型固定，请新增属性并迁移值", field=field)
        opts = item["options"]
        if opts and (item["type"] not in {"select", "multi_select"} or field in FREE_TEXT_PROPERTIES):
            fail("此属性类型不可配置选项", field=field)
        option_ids = {opt["option_id"] for opt in opts}
        labels = [opt["label"].casefold() for opt in opts if not opt["retired"]]
        if len(option_ids) != len(opts) or len(set(labels)) != len(labels):
            fail("选项 ID 或有效选项名称重复", field=field)
        if old and ({opt["option_id"] for opt in old["options"]} - option_ids):
            fail("需要保留已定义的选项。停止使用时，请归档该选项", field=field)


def save_property_schema(service, actor, pid, form, idempotency_key):
    from .models import KnowledgePropertySchema

    values = form.model_dump(mode="json")
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")

        def write():
            s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
            previous = freeze_property_schema(s, pid)
            service._version(previous["schema_version"], values["expected_schema_version"])
            properties = values["properties"]
            _validate_schema(properties, previous)
            schema = _schema(previous["schema_version"] + 1, properties)
            s.add(
                KnowledgePropertySchema(
                    project_id=pid,
                    schema_version=schema["schema_version"],
                    definitions_json=properties,
                    sha256=schema["sha256"],
                    created_by=actor.id,
                    created_at=now(),
                )
            )
            service.audit(s, actor, pid, "knowledge.property_schema.save", str(schema["schema_version"]))
            return schema

        return service.idem(s, actor, pid, "knowledge.property_schema.save", idempotency_key, values, write)


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 300:
        fail("请输入 1–300 字符的文本，或通过恢复／屏蔽继承清空值", field=field)
    return value.strip()


def normalize_value(definition, value, *, allow_retired=False, import_labels=False):
    field, kind = definition["property_id"], definition["type"]
    if kind == "text":
        return _text(value, field)
    if kind == "boolean":
        if type(value) is not bool:
            fail("属性值必须是布尔值", field=field)
        return value
    if kind == "number":
        if type(value) not in {int, float} or abs(value) > MAX_SAFE_NUMBER or not isfinite(value):
            fail("属性值必须是 JavaScript 安全整数范围内的有限数值", field=field)
        return int(value) if value == int(value) else value
    if kind == "date":
        try:
            if import_labels and type(value) is date:
                return value.isoformat()
            if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
        fail("日期必须采用有效的 YYYY-MM-DD 格式", field=field)
    values = value if kind == "multi_select" else [value]
    if not isinstance(values, list) or len(values) > MAX_TEXT_LIST:
        fail(f"多值属性最多接受 {MAX_TEXT_LIST} 个选项", field=field)
    if field in FREE_TEXT_PROPERTIES:
        return list(dict.fromkeys(_text(item, field) for item in values))
    options = {opt["option_id"]: opt for opt in definition["options"] if allow_retired or not opt["retired"]}
    labels = {option["label"]: key for key, option in options.items()} if import_labels else {}
    normalized = []
    for item in values:
        if not isinstance(item, str):
            fail("请选择属性定义中的选项", field=field)
        key = item if item in options else labels.get(item)
        if key is None:
            fail("请选择属性定义中的有效选项", field=field)
        if key not in normalized:
            normalized.append(key)
    return normalized if kind == "multi_select" else normalized[0]


def _sidecar(revision, schema_version):
    prior = revision.metadata_json.get("knowledge_properties", {}) if revision else {}
    return {
        "version": 1,
        "schema_version": schema_version,
        **({"imported": prior["imported"]} if "imported" in prior else {}),
        "document": dict(prior.get("document", {})),
        "sections": {key: dict(entries) for key, entries in prior.get("sections", {}).items()},
    }


def prepare_property_edit(service, s, actor, analysis, document, old_revision, final_chapters, patches):
    """Validate a coordinated save and return its next immutable metadata fragment."""
    if not patches:
        return {}
    schema = freeze_property_schema(s, analysis.project_id)
    definitions = _by_id(schema)
    sidecar = _sidecar(old_revision, schema["schema_version"])
    from .documents import DocumentService

    chapters = {}
    previous = {}
    if any((patch.section_key if isinstance(patch, PropertyPatch) else patch.get("section_key")) for patch in patches):
        previous = {row.entity_id: row for row in DocumentService._sections(s, document, old_revision, analysis.id)}
        for row in final_chapters:
            if row.metadata_json.get("document_key") != document.stable_key:
                continue
            item = s.get(Entity, row.entity_id)
            if item and item.type == "section" and item.project_id == analysis.project_id:
                chapters[item.stable_key] = row
            elif not isinstance(row, Revision) and not item and isinstance(row.locator.get("sectionKey"), str):
                chapters[row.locator["sectionKey"]] = row
    seen = set()
    for patch in patches:
        values = patch.model_dump(exclude_unset=True) if isinstance(patch, PropertyPatch) else patch
        section_key, property_id, op = values.get("section_key"), values["property_id"], values["op"]
        target = (section_key, property_id)
        if target in seen:
            fail("同一对象的同一属性不能重复修改", field=property_id)
        seen.add(target)
        field = definitions.get(property_id)
        if field is None or field["retired"] and op == "set":
            fail("属性已归档或不存在", field=property_id)
        if section_key is not None:
            row = chapters.get(section_key)
            basis = (row if isinstance(row, Revision) else previous.get(row.entity_id)) if row is not None else None
            if row is None or basis is not None and not service._visible_revision(s, actor, analysis.project_id, basis):
                fail("找不到可读取的目标章节", code="VKS_TARGET_UNAVAILABLE", status=404)
            layer = sidecar["sections"].setdefault(section_key, {})
        else:
            layer = sidecar["document"]
        if op == "set":
            layer[property_id] = {"value": normalize_value(field, values.get("value"))}
        elif op == "block_inheritance":
            layer[property_id] = {"inherit": False}
        elif op == "unset_override":
            layer.pop(property_id, None)
        else:
            fail("未知属性操作", field=property_id)
    sidecar["sections"] = {key: layer for key, layer in sidecar["sections"].items() if layer}
    return {"knowledge_properties": sidecar}


def effective_properties(revision, schema, section_key=None):
    """Resolve only facts from this document revision and its exact section key."""
    sidecar = revision.metadata_json.get("knowledge_properties")
    if not sidecar:
        return {}
    fields = schema.get("properties", ())
    source = sidecar.get("imported", {}).get("document", {})
    document = sidecar.get("document", {})
    section = sidecar.get("sections", {}).get(section_key, {}) if section_key is not None else {}
    output = {}
    for definition in fields:
        field = definition["property_id"]
        if field in section:
            origin, entry, inherited = "section", section[field], False
        elif section_key is not None and not definition["inherit_to_sections"]:
            continue
        elif field in document:
            origin, entry, inherited = "document", document[field], section_key is not None
        elif field in source:
            origin, entry, inherited = "source", source[field], section_key is not None
        else:
            continue
        if entry.get("inherit") is False:
            output[field] = {"value": None, "origin": "blocked", "inherited": inherited}
        elif "value" in entry and entry["value"] is not None:
            output[field] = {"value": entry["value"], "origin": origin, "inherited": inherited}
    return output


def fallback_property_values(revision, schema, section_key=None):
    """Values that an explicit reset would expose at the selected level."""
    if section_key is not None:
        inheritable = {field["property_id"] for field in schema["properties"] if field["inherit_to_sections"]}
        return {
            key: row["value"]
            for key, row in effective_properties(revision, schema).items()
            if key in inheritable and row["value"] is not None
        }
    source = revision.metadata_json.get("knowledge_properties", {}).get("imported", {}).get("document", {})
    return {
        field["property_id"]: source[field["property_id"]]["value"]
        for field in schema["properties"]
        if "value" in source.get(field["property_id"], {})
    }


class _FrontmatterLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for raw_key, raw_value in node.value:
            key = self.construct_object(raw_key, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise yaml.YAMLError("Expected distinct text keys")
            mapping[key] = self.construct_object(raw_value, deep=deep)
        return mapping


def _frontmatter(markdown):
    bounds = frontmatter_bounds(markdown)
    if bounds is None:
        return {}
    start, end, _ = bounds
    header = markdown[start:end]
    if len(header.encode()) > 16384:
        fail("Markdown 属性信息超过大小限制", field="frontmatter")
    try:
        for index, token in enumerate(yaml.scan(header, Loader=_FrontmatterLoader)):
            if index >= 512 or isinstance(token, (yaml.AliasToken, yaml.AnchorToken, yaml.TagToken)):
                raise yaml.YAMLError("Unsupported frontmatter token")
        values = yaml.load(header, Loader=_FrontmatterLoader)
    except (yaml.YAMLError, RecursionError, ValueError) as error:
        raise DomainError(
            "VKS_INVALID_INPUT", "Markdown 属性信息必须是简单的 YAML 数据映射", 422, {"field": "frontmatter"}
        ) from error
    if not isinstance(values, dict):
        fail("Markdown 属性信息必须是键值映射", field="frontmatter")
    return values


def _imported_enum(field, value, previous_value, previous_entry):
    multi = field["type"] == "multi_select"
    tokens = value if multi else [value]
    if not isinstance(tokens, list) or len(tokens) > MAX_TEXT_LIST or not all(isinstance(t, str) for t in tokens):
        fail("请选择属性定义中的有效选项", field=field["property_id"])
    known = dict(previous_entry.get("option_bindings", {}))
    if previous_entry and not known:
        # Earlier 4.1 revisions recorded the ordered, deduplicated option IDs.
        # Distinct source tokens and IDs of equal cardinality map in the same order.
        old_tokens = previous_value if multi else [previous_value]
        ids = previous_entry["value"] if multi else [previous_entry["value"]]
        if isinstance(old_tokens, list) and all(isinstance(t, str) for t in old_tokens):
            unique = list(dict.fromkeys(old_tokens))
            if len(unique) == len(ids):
                known = dict(zip(unique, ids, strict=True))
    if previous_entry and previous_value == value and not known:
        return previous_entry
    single = {**field, "type": "select"}
    bindings = {}
    for token in tokens:
        if token in known:
            bindings[token] = normalize_value(single, known[token], allow_retired=True)
        else:
            bindings[token] = normalize_value(single, token, import_labels=True)
    ids = list(dict.fromkeys(bindings.values()))
    return {"value": ids if multi else ids[0], "option_bindings": bindings}


def prepare_imported_properties(s, pid, source, prior, *, schema=None):
    """Carry explicit overrides forward while replacing only the source layer."""
    revision = source.revision
    prior_revision = prior.revision if prior else None
    if prior_revision and prior_revision.id == revision.id:
        return {}
    meta = revision.metadata_json
    current = meta.get("knowledge_properties")
    old = prior_revision.metadata_json.get("knowledge_properties") if prior_revision else None
    if current and current.get("mapped_content_sha256") == revision.semantic_content_sha256:
        # A portable record is bound to this exact parsed document. Its
        # historical source IDs must not be relabelled using the destination schema.
        if not old:
            return {}
        sections = dict(current.get("sections", {}))
        for key, fields in old.get("sections", {}).items():
            sections[key] = {**sections.get(key, {}), **fields}
        return {"knowledge_properties": {
            **current, "document": {**current.get("document", {}), **old.get("document", {})}, "sections": sections,
        }}
    raw = _frontmatter(revision.content) if source.path.lower().endswith((".md", ".markdown", ".mdown")) else {}
    if not raw and not current and not old:
        return {}
    schema = schema or freeze_property_schema(s, pid)
    # Existing revisions passed through an import refresh can carry their own
    # sidecar. Prior user overrides take precedence over newly parsed source data.
    sidecar = _sidecar(prior_revision if old else revision, schema["schema_version"])
    previous_source = (old or {}).get("imported", {})
    previous_raw = {}
    if prior and prior.artifact and prior.artifact.sha256 == previous_source.get("source_content_sha256"):
        previous_raw = _frontmatter(prior_revision.content)
    imported = {}
    for field in schema["properties"]:
        key, field_id = field["key"], field["property_id"]
        value = raw.get(key)
        if value is None or isinstance(value, str) and not value.strip():
            continue
        previous_entry = previous_source.get("document", {}).get(field_id, {})
        previous_value = previous_raw.get(key)
        if field["retired"]:
            if previous_entry and type(value) is type(previous_value) and value == previous_value:
                imported[field_id] = previous_entry
        elif field["type"] in {"select", "multi_select"} and field_id not in FREE_TEXT_PROPERTIES:
            imported[field_id] = _imported_enum(field, value, previous_value, previous_entry)
        else:
            imported[field_id] = {"value": normalize_value(field, value, import_labels=True)}
    if imported and source.artifact:
        sidecar["imported"] = {"source_content_sha256": source.artifact.sha256, "document": imported}
    else:
        sidecar.pop("imported", None)
    return {"knowledge_properties": sidecar} if sidecar != current else {}
