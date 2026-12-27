"""Bettong's JSON Schemas: loading them, and validating instances against them."""

import re
from collections.abc import Iterable, Iterator
from functools import cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator

from bettong.canonical import loads_strict
from bettong.errors import ValidationError
from bettong.schemas._evidence import Check, compile_evidence

KINDS: tuple[str, ...] = (
    "contract",
    "data-sources",
    "evidence",
    "audit-report",
    "manifest",
    "ledger-event",
    "attestation",
    "capability-manifest",
    "run-state",
    "rules",
    "example",
)

_MAX_PROBLEMS = 20
_MAX_NAME = 80
_SHA256 = re.compile(r"[0-9a-f]{64}")


@cache
def load_schema(kind: str) -> dict[str, Any]:
    """Return the Draft 2020-12 schema for kind, read from the package data and cached.

    The cached dict is shared: callers must not mutate it. Raises ValidationError (unknown_schema) when
    kind is not in KINDS.
    """
    if kind not in KINDS:
        raise ValidationError(
            f"unknown schema kind {kind!r}",
            code="unknown_schema",
            next_action=f"Use one of: {', '.join(KINDS)}.",
        )
    return loads_strict((files(__name__) / f"{kind}.schema.json").read_bytes())


@cache
def _validator(kind: str) -> Draft202012Validator:
    return Draft202012Validator(load_schema(kind))


@cache
def _evidence_check() -> Check | None:
    return compile_evidence(load_schema("evidence"))


def _plain_rows(rows: object) -> bool:
    """Return True when rows is what the evidence schema's "rows" allows.

    The same rule as in the schema, read by hand: jsonschema takes about a millisecond for each record's rows.
    False says nothing: the schema then judges, and names what is wrong.
    """
    return type(rows) is dict and all(
        type(table) is str
        and type(found) is list
        and all(
            type(row) is dict
            and len(row) == 3
            and type(ref := row.get("ref")) is str
            and ref != ""
            and type(sha256 := row.get("source_sha256")) is str
            and _SHA256.fullmatch(sha256) is not None
            and type(values := row.get("values")) is dict
            and all(type(name) is str and type(text) is str for name, text in values.items())
            for row in found
        )
        for table, found in rows.items()
    )


def validate_author_draft(draft: Any, *, recording: bool = False) -> None:
    """Validate just the contract fields needed to prepare or record an example (schema_invalid)."""
    fields = ["tables", "claims", "documents"]
    if recording:
        fields.append("investigation")
    schema = {**load_schema("contract"), "required": fields}
    part = {key: draft[key] for key in fields if key in draft} if isinstance(draft, dict) else draft
    problems = [_describe(error) for error in Draft202012Validator(schema).iter_errors(part)]
    problems.extend(f"{_location(path)}: float is not allowed" for path in _float_paths(part))
    raise_problems("draft", problems, code="schema_invalid", next_action="Complete the listed draft fields.")


def validate_instance(kind: str, instance: Any) -> None:
    """Check instance against the schema for kind, and reject every Python float outside contract extensions.

    Raises ValidationError (schema_invalid). The message lists each problem as "JSON path: detail", sorted
    and capped at 20. Missing and unexpected field names are listed; values are never echoed, so secrets in
    the instance do not leak into the message. An instance nested too deeply to check is also schema_invalid.
    """
    problems: set[str] = set()
    schema = load_schema(kind)
    if kind == "evidence" and type(instance) is dict:
        check = _evidence_check()
        if check is not None and check(instance):
            return
        if _plain_rows(instance.get("rows")):
            instance = {**instance, "rows": {}}  # checked above, so only the rest is left
    try:
        problems.update(_describe(error) for error in _validator(kind).iter_errors(instance))
    except RecursionError:
        problems.add("$: nested too deeply to check")
    floats = instance
    if kind == "contract" and isinstance(instance, dict):
        floats = {key: value for key, value in instance.items() if key != "extensions"}
    # Verdict-bearing numbers are exact strings. JSON 1.0 passes "integer", so floats are refused here.
    problems.update(f"{_location(path)}: float is not allowed" for path in _float_paths(floats))
    raise_problems(
        kind,
        problems,
        code="schema_invalid",
        next_action=f"Correct the listed fields to match the {schema['properties']['schema']['const']} schema.",
    )


def raise_problems(
    subject: str, problems: Iterable[str], *, code: str, next_action: str, more: int = 0
) -> None:
    """Raise ValidationError listing problems when there are any: sorted, at most 20, then a count of the rest.

    The message reads "<subject> is invalid: ...". more counts problems that sort after those given and were not
    kept. Returns without effect when problems is empty.
    Raises ValidationError with the given code. No side effects.
    """
    listed = sorted(set(problems))
    if not listed:
        return
    message = "; ".join(listed[:_MAX_PROBLEMS])
    if len(listed) + more > _MAX_PROBLEMS:
        message += f"; and {len(listed) + more - _MAX_PROBLEMS} more"
    raise ValidationError(f"{subject} is invalid: {message}", code=code, next_action=next_action)


def _describe(error: Any) -> str:
    # jsonschema's error attributes are loosely typed, so the parameter is Any.
    where = _location(tuple(error.absolute_path))
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return f"{where}: missing {_names(missing)}"
    if error.validator == "additionalProperties":
        known = error.schema.get("properties", {})
        return f"{where}: unexpected {_names(key for key in error.instance if key not in known)}"
    if "propertyNames" in error.schema_path:  # the failing value is then the offending key itself
        return f"{where}: key {_names([error.instance])} is not allowed"
    return f"{where}: {error.validator} {error.validator_value!r}"


def _names(keys: Iterable[object]) -> str:
    return ", ".join(repr(_name(str(key))) for key in keys)


def _name(key: str) -> str:
    return key if len(key) <= _MAX_NAME else key[:_MAX_NAME] + "..."


def _float_paths(node: Any) -> Iterator[tuple[str | int, ...]]:
    # Keep one iterator per open container, not a copy of every sibling's path.
    # Only materialize paths that must actually be reported.
    if isinstance(node, float):
        yield ()
        return
    path: list[str | int] = []
    stack: list[Iterator[tuple[str | int, Any]]] = []
    while True:
        if isinstance(node, dict):
            stack.append(iter(node.items()))
        elif isinstance(node, list):
            stack.append(enumerate(node))
        elif isinstance(node, float):
            yield tuple(path)
        while stack:
            del path[len(stack) - 1 :]
            pair = next(stack[-1], None)
            if pair is not None:
                key, node = pair
                path.append(key)
                break
            stack.pop()
        else:
            return


def _location(path: tuple[str | int, ...]) -> str:
    return "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)
