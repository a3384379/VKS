"""Request classification from the registered MCP contract and API route templates."""

from functools import lru_cache
from typing import Literal

from sqlalchemy import case, or_

CheckKind = Literal["health", "deployment"]
Access = Literal["read", "write", "unknown"]
READ_METHODS = ("GET ", "HEAD ", "OPTIONS ")
WRITE_METHODS = ("PUT ", "POST ", "PATCH ", "DELETE ")
# Only include POST routes that perform an explicitly read-only query.
QUERY_ROUTES = (
    "POST /api/v1/projects/{pid}/search",
    "POST /api/v4/projects/{pid}/knowledge/query",
    "POST /api/v4/projects/{pid}/document-references/query",
)


@lru_cache(maxsize=1)
def tool_modes():
    from .mcp_gateway import TOOLS

    modes = {}
    for name, spec in TOOLS.items():
        hint = spec.get("annotations", {}).get("readOnlyHint")
        if isinstance(hint, bool):
            modes[name] = "read" if hint else "write"
    return modes


def access_mode(operation):
    if operation.startswith(READ_METHODS) or operation in QUERY_ROUTES:
        return "read"
    if operation.startswith(WRITE_METHODS):
        return "write"
    return tool_modes().get(operation, "unknown")


def access_expression(operation):
    """Apply the same classification before keyset pagination, including for legacy rows."""
    def matches(mode, methods, extra=()):
        names = [name for name, value in tool_modes().items() if value == mode]
        return or_(operation.in_([*names, *extra]), *(operation.like(method + "%") for method in methods))

    return case(
        (matches("read", READ_METHODS, QUERY_ROUTES), "read"),
        (matches("write", WRITE_METHODS), "write"),
        else_="unknown",
    )


def check_eligible(operation, parent_id, sync_id):
    return not parent_id and not sync_id and access_mode(operation) == "read"
