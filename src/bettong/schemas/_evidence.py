"""Compile the small, closed schema fragment used by evidence records.

Only positive matches bypass the general validator. Any new schema shape,
unrecognized keyword or non-plain input goes through the diagnostic path.
"""

import re
from collections.abc import Callable
from typing import Any

Check = Callable[[Any], bool]


def compile_evidence(schema: dict[str, Any]) -> Check | None:
    """Compile strict JSON predicates for a single schema with local definitions."""
    definitions = schema["$defs"]

    def compile_node(node: dict[str, Any]) -> Check:
        keys = set(node)
        if keys == {"$ref"} and node["$ref"].startswith("#/$defs/"):
            return compile_node(definitions[node["$ref"].removeprefix("#/$defs/")])
        if keys == {"const"} and type(node["const"]) is str:
            literal = node["const"]
            return lambda v: type(v) is str and v == literal
        if keys == {"enum"} and all(type(item) is str for item in node["enum"]):
            choices = frozenset(node["enum"])
            return lambda v: type(v) is str and v in choices
        kind = node.get("type")
        if kind == ["string", "null"] and keys == {"type"}:
            return lambda v: v is None or type(v) is str
        if kind == "string":
            if keys == {"type"}:
                return lambda v: type(v) is str
            if keys == {"type", "minLength"}:
                length = node["minLength"]
                return lambda v: type(v) is str and len(v) >= length
            if keys == {"type", "pattern"}:
                pattern = re.compile(node["pattern"])
                return lambda v: type(v) is str and pattern.search(v) is not None
        if kind == "integer" and keys == {"type", "minimum"}:
            minimum = node["minimum"]
            return lambda v: type(v) is int and v >= minimum
        if kind == "object" and keys == {"type", "additionalProperties"}:
            each = compile_node(node["additionalProperties"])
            return lambda v: type(v) is dict and all(type(k) is str and each(x) for k, x in v.items())
        if kind == "object" and keys == {"type", "required", "properties", "additionalProperties"}:
            if node["additionalProperties"] is not False:
                raise ValueError
            required = frozenset(node["required"])
            checks = {k: compile_node(s) for k, s in node["properties"].items()}

            def matches(v: Any) -> bool:
                return (
                    type(v) is dict
                    and required <= v.keys() <= checks.keys()
                    and all(type(k) is str and checks[k](x) for k, x in v.items())
                )

            return matches
        if kind == "array" and keys <= {"type", "items", "uniqueItems"}:
            item = compile_node(node["items"])
            unique = node.get("uniqueItems", False)

            def array(v: Any) -> bool:
                if type(v) is not list or not all(map(item, v)):
                    return False
                # Uniqueness in the evidence schema is used only for strings.
                return not unique or (all(type(x) is str for x in v) and len(set(v)) == len(v))

            return array
        raise ValueError

    try:
        return compile_node({k: v for k, v in schema.items() if k not in {"title", "$schema", "$defs"}})
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
