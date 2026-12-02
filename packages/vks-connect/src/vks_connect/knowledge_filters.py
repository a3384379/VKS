"""Evaluate typed predicates over already authorized knowledge properties."""

DATE_TIME_FIELDS = {"updated_at", "body_updated_at"}


def matches(fields, node):
    if "and" in node:
        return all(matches(fields, item) for item in node["and"])
    if "or" in node:
        return any(matches(fields, item) for item in node["or"])
    field, op = node["field"], node["op"]
    current = fields.get(field)
    if op == "exists":
        return current is not None
    if op == "missing":
        return current is None
    if current is None:
        return False
    other = node["value"]
    if field in DATE_TIME_FIELDS:
        current = current[:10]
    if op == "eq":
        return current == other
    if op == "ne":
        return current != other
    if op == "contains":
        return other.casefold() in current.casefold()
    if op == "range":
        return other[0] <= current <= other[1]
    if op == "contains_any":
        return any(item in current for item in other)
    if op == "contains_all":
        return all(item in current for item in other)
    raise ValueError("invalid predicate operator")
