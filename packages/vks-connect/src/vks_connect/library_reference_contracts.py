"""Input fields for offline document references."""

RESOLUTIONS = (
    "resolved", "missing_document", "missing_section", "ambiguous", "out_of_scope", "unavailable", "unsupported"
)
CONTENT_STATES = ("unchanged", "changed", "unknown")

ID_PROPERTY = {"type": "string", "pattern": "^[a-zA-Z0-9_.:-]{1,96}$"}
FILTER_PROPERTIES = {
    "resolution_status": {"type": "array", "items": {"enum": list(RESOLUTIONS)}, "minItems": 1, "uniqueItems": True},
    "content_status": {"type": "array", "items": {"enum": list(CONTENT_STATES)}, "minItems": 1, "uniqueItems": True},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
    "cursor": {"type": "string", "minLength": 1, "maxLength": 256},
}
READ_PROPERTIES = {
    **FILTER_PROPERTIES,
    "document_revision_id": ID_PROPERTY,
    "section_id": ID_PROPERTY,
    "direction": {"enum": ["outgoing", "incoming", "both"], "default": "both"},
    "include_excluded": {"type": "boolean", "default": False},
}
CHECK_PROPERTIES = {
    **FILTER_PROPERTIES,
    "include_excluded": {"type": "boolean", "default": False},
    "document_revision_ids": {
        "type": "array", "items": ID_PROPERTY, "minItems": 1, "maxItems": 100, "uniqueItems": True,
    },
}

REFERENCE_DIRECTIONS = ("outgoing", "incoming", "both")
