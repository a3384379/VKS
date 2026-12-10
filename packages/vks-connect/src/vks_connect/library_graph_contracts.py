"""MCP contracts for reads over the embedded graph and document projections."""

PARTS = {
    "steps": 40, "transitions": 100, "data_objects": 100, "effects": 240,
    "impacts": 100, "gaps": 1000, "evidence": 1000,
}
TRACE_LIMITS = {"max_depth": 4, "max_nodes": 40, "max_edges": 100}

LIST_GRAPHS = "list_vks_library_graphs"
READ_GRAPH = "read_vks_library_graph"
TRACE_FLOW = "trace_vks_library_flow"
READ_DOCUMENT = "read_vks_library_document"

TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
COUNT = {"type": "integer", "minimum": 0}
ID = {**TEXT, "minLength": 1, "maxLength": 96, "pattern": "^[a-zA-Z0-9_.:-]+$"}
HASH = {**TEXT, "pattern": "^[a-f0-9]{64}$"}
REF = {**TEXT, "minLength": 1, "maxLength": 160}
CURSOR = {**TEXT, "minLength": 1, "maxLength": 1024}


def enum(*values):
    return {"enum": list(values)}


def nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def array(schema, maximum):
    return {"type": "array", "items": schema, "maxItems": maximum}


def integer(minimum, maximum, default):
    return {"type": "integer", "minimum": minimum, "maximum": maximum, "default": default}


def obj(properties, required=None, *, allow_extra=False):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else list(required),
            "additionalProperties": allow_extra}


def branches(*schemas):
    # Top level tools/list schemas expose all argument names, and the
    # operation-specific branches decide which combinations are valid.
    fields = {key: value for schema in schemas for key, value in schema["properties"].items()}
    fields["operation"] = enum(*dict.fromkeys(schema["properties"]["operation"]["const"] for schema in schemas))
    if "part" in fields:
        fields["part"] = enum("summary", *PARTS)
    return {**obj(fields, ("library_ref", "operation")), "oneOf": list(schemas)}


def scoped(schema):
    return {
        **schema,
        "dependentRequired": {"view_id": ["view_row_version"], "view_row_version": ["view_id"]},
        "if": {"required": ["dependency_scope"], "properties": {"dependency_scope": {"const": "within_view"}}},
        "then": {"required": ["view_id", "view_row_version"]},
    }


view = {
    "view_id": ID, "view_row_version": {"type": "integer", "minimum": 1},
    "dependency_scope": {**enum("within_release", "within_view"), "default": "within_release"},
}
file = {"library_ref": HASH}
graph = {**file, "graph_ref": REF}
scene = {**graph, "operation": {"const": "scene"}, "scenario_key": ID}
doc = {**file, "document_revision_id": ID, "offset": integer(0, 2_147_483_647, 0), **view}
limit = integer(1, 50, 20)
max_chars = integer(100, 8000, 4000)

INPUTS = {
    LIST_GRAPHS: obj({**file, "query": {**TEXT, "maxLength": 160, "default": ""},
                      "limit": limit, "cursor": CURSOR}, file),
    READ_GRAPH: branches(
        obj({**graph, "operation": {"const": "overview"}}),
        obj({**scene, "part": {"const": "summary", "default": "summary"}}, scene),
        obj({**scene, "part": enum(*PARTS), "limit": limit, "cursor": CURSOR}, (*scene, "part")),
        scoped(obj({**graph, "operation": {"const": "evidence"}, "scenario_key": ID, "evidence_key": ID,
                    "max_chars": max_chars, "cursor": CURSOR, **view},
                   (*graph, "operation", "scenario_key", "evidence_key"))),
    ),
    TRACE_FLOW: obj({**graph, "scenario_key": ID, "start_step_key": ID,
                     "direction": {**enum("outgoing", "incoming", "both"), "default": "outgoing"},
                     "max_depth": integer(0, TRACE_LIMITS["max_depth"], 2),
                     "max_nodes": integer(1, TRACE_LIMITS["max_nodes"], 20),
                     "max_edges": integer(1, TRACE_LIMITS["max_edges"], 40),
                     "include_impacts": {**BOOL, "default": False}}, (*graph, "scenario_key", "start_step_key")),
    READ_DOCUMENT: branches(
        scoped(obj({**doc, "operation": {"const": "toc"}, "limit": limit}, (*file, "document_revision_id", "operation"))),
        scoped(obj({**doc, "operation": {"const": "read"}, "max_chars": max_chars},
                   (*file, "document_revision_id", "operation"))),
    ),
}

scope = obj({**file, "project_id": ID, "snapshot_id": ID, "manifest_sha256": HASH})
source_scope = obj({"project_id": ID, "source_release_id": nullable(ID), "release_no": TEXT})
graph_summary = {
    "graph_ref": REF, "graph_key": ID, "title": TEXT, "menu_label": TEXT, "scenario_count": COUNT,
    "default_scenario_key": ID, "origin_exact": BOOL, "source_scope": source_scope,
}
scene_summary = {"key": ID, "label": TEXT, "counts": obj({part: COUNT for part in PARTS})}
origin = obj({"source_release_id": ID, "document_revision_id": ID, "section_revision_id": ID,
              "revision_fingerprint": HASH, "body_sha256": HASH,
              "relation_to_readable": enum("same_revision", "verified_equivalent")})
locator = obj({"storage": enum("documents", "graph_evidence_sections"),
               "document_revision_id": ID, "section_revision_id": ID})
truncation = {"truncated": BOOL, "stop_reasons": array(enum(
    "item_budget_exceeded", "response_budget", "depth_limit", "node_limit", "edge_limit",
), 5)}
location = obj({"route": TEXT, "frame_path": array(TEXT, 40), "package_id": ID,
                "label": TEXT, "target_label": TEXT, "selector": TEXT, "state": TEXT,
                "open_steps": array({"type": "object"}, 100)}, ("label",), allow_extra=True)
module = {"key": ID, "label": TEXT, "kind": enum("menu", "service", "external")}
step = {"key": ID, "label": TEXT, "module_key": ID, "action": TEXT, "evidence_keys": array(ID, 1000),
        "knowledge": array(obj({"kind": TEXT, "text": TEXT, "condition": nullable(TEXT), "evidence_key": ID}), 1000)}
edge = {"key": ID, "from_step": ID, "to_step": ID, "kind": enum("next", "conditional", "async", "check", "retry"),
        "condition": TEXT, "outcome": TEXT, "evidence_keys": array(ID, 1000)}
impact = {"key": ID, "scenario_key": ID, "source_step_key": ID, "source_effect_keys": array(ID, 100),
          "target_graph_key": ID, "target_scenario_key": ID, "target_label": TEXT, "kind": TEXT, "label": TEXT,
          "condition": TEXT, "basis": TEXT, "timing": TEXT, "status": enum("documented", "needs_confirmation"),
          "evidence_keys": array(ID, 1000)}
sections = {
    "steps": obj(step, ("key", "label"), allow_extra=True),
    "transitions": obj(edge, ("key", "from_step", "to_step", "kind"), allow_extra=True),
    "data_objects": obj({"key": ID, "label": TEXT, "correlation_keys": array(TEXT, 100)}, ("key",), allow_extra=True),
    "effects": obj({"key": ID, "step_key": ID, "object_key": ID, "operation": TEXT, "timing": TEXT,
                    "condition": TEXT, "before": TEXT, "after": TEXT, "field": nullable(TEXT),
                    "evidence_keys": array(ID, 1000)}, ("key",), allow_extra=True),
    "impacts": obj(impact, ("key",), allow_extra=True),
    "gaps": obj({"key": ID, "target_key": ID, "question": TEXT, "missing_evidence": TEXT, "status": TEXT},
                ("key",), allow_extra=True),
    "evidence": obj({"key": ID, "label": TEXT, "document_label": TEXT, "claim": TEXT,
                     "document_revision_id": ID, "section_revision_id": ID, "origin": origin},
                    ("key", "document_revision_id", "section_revision_id"), allow_extra=True),
}


def result(operation, fields, optional=()):
    properties = {"scope": scope, "operation": {"const": operation},
                  "scope_applied": enum("library_only", "within_view"), **truncation, **fields}
    return obj(properties, (key for key in properties if key not in optional))


def paged(items, placeholder, cursor=True):
    row = {"anyOf": [items, obj({**placeholder, "item_budget_exceeded": {"const": True}})]}
    return {"items": array(row, 50), "offset": COUNT, "total_items": COUNT,
            **({"next_cursor": nullable(CURSOR)} if cursor else {"next_offset": nullable(COUNT)})}


text_page = {"offset": COUNT, "total_chars": COUNT, "content": {**TEXT, "maxLength": 8000}}
document = {"document_revision_id": ID, "title": TEXT,
            "partial": BOOL, "has_full_markdown": BOOL, "file_url": nullable(TEXT)}

OUTPUTS = {
    LIST_GRAPHS: result("list", {"index_state": enum("ready", "partial", "not_available"),
                                 **paged(obj(graph_summary), {"graph_ref": REF})}),
    READ_GRAPH: {"oneOf": [
        result("overview", {**graph_summary, "menu": location, "scenarios": array(obj(scene_summary), 12)}),
        result("scene", {**graph_summary, "scenario_key": ID, "part": {"const": "summary"}, "scene": obj({
            **scene_summary, "applicability": TEXT, "main_path": array(ID, 40),
            "start_step": ID, "terminal_steps": array(ID, 40), "modules": array(obj(module, ("key",)), 40),
        })}),
        *(result("scene", {**graph_summary, "scenario_key": ID, "part": {"const": part},
                           **paged(shape, {"key": ID})}) for part, shape in sections.items()),
        result("evidence", {
            **graph_summary, "scenario_key": ID, "evidence_key": ID, "origin": nullable(origin),
            "source_relation": enum("current", "historical", "verified_equivalent", "unknown"),
            "body_sha256": HASH, "readable_locator": locator, "file_url": nullable(TEXT),
            "link_precision": enum("section", "graph_evidence", "unavailable"), "has_images": BOOL,
            "reference_source": {**TEXT, "maxLength": 4000}, "reference_source_truncated": BOOL,
            **text_page, "next_cursor": nullable(CURSOR),
        }, ("reference_source", "reference_source_truncated")),
    ]},
    TRACE_FLOW: result("trace", {
        **graph_summary, "scenario_key": ID, "start_step_key": ID, "direction": enum("outgoing", "incoming", "both"),
        "nodes": array(obj({**step, "depth": COUNT}, ("key", "label", "depth"), allow_extra=True), 40),
        "edges": array(obj({**edge, "traversal": enum("outgoing", "incoming")},
                           ("key", "from_step", "to_step", "kind", "traversal"), allow_extra=True), 100),
        "impacts": array(obj({**impact, "target_status": enum("resolved", "ambiguous", "target_unavailable"),
                              "target_graph_ref": nullable(REF)},
                             ("key", "target_status", "target_graph_ref"), allow_extra=True), 100),
    }),
    READ_DOCUMENT: {"oneOf": [
        result("toc", {**document, **paged(obj({"section_id": ID, "title": TEXT,
                                                "start_line": nullable(COUNT), "file_url": TEXT}),
                                           {"section_id": ID}, cursor=False)}),
        result("read", {**document, **text_page, "next_offset": nullable(COUNT)}),
    ]},
}
OUTPUTS = {name: obj({"data": schema}) for name, schema in OUTPUTS.items()}

DESCRIPTIONS = {
    LIST_GRAPHS: "列出已固定成品库中的图谱及来源。仅按成品库范围读取。",
    READ_GRAPH: "读取指定图谱概览、场景分段或精确证据正文。历史来源与可读位置分别报告。",
    TRACE_FLOW: "沿保存的场景连线进行有界只读追踪。反查保留业务连线原方向。",
    READ_DOCUMENT: "分页读取准确文档修订的目录或已导出的完整 Markdown。",
}
