"""Data-only receipts for diagnostic comparisons of two projected report streams."""

import re
from collections.abc import Iterable
from itertools import islice
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict, sha256_hex
from bettong.correspondence import Comparison, Row, compare
from bettong.errors import ValidationError

LIMIT = 8 * 1024 * 1024
_SCHEMA = "bettong.projection.v1"
_DIGEST = re.compile("[0-9a-f]{64}")


def _check(ok: bool) -> None:
    if not ok:
        raise ValidationError("Invalid or inconsistent diagnostic projection.", code="projection_invalid")


def _label(value: str) -> bool:
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable() and bool(value.strip())


def record(
    frame: tuple[str, ...],
    primary: Iterable[Row],
    secondary: Iterable[Row],
    *,
    names: tuple[str, ...],
    units: tuple[str, ...],
    sources: tuple[tuple[str, str], ...],
    fields: int,
    allow_empty: bool = False,
) -> bytes:
    """Encode a comparison, preserving reader rows and declared source digests."""
    _check(
        type(names) is tuple
        and type(units) is tuple
        and 1 <= len(names) == len(units) <= 64
        and all(map(_label, names + units))
        and len(set(names)) == len(names)
    )
    _check(
        type(sources) is tuple
        and 1 <= len(sources) <= 1024
        and all(
            type(pair) is tuple
            and len(pair) == 2
            and _label(pair[0])
            and type(pair[1]) is str
            and bool(_DIGEST.fullmatch(pair[1]))
            for pair in sources
        )
        and len({k for k, _ in sources}) == len(sources)
    )
    left, right = tuple(islice(primary, 1026)), tuple(islice(secondary, 1026))
    result = compare(frame, left, right, fields=fields, allow_empty=allow_empty)
    _check(len(left[0][2]) == len(names))
    data = canonical_json_bytes(
        dict(
            schema=_SCHEMA,
            frame=frame,
            primary=left,
            secondary=right,
            names=names,
            units=units,
            sources=sources,
            fields=fields,
            allow_empty=allow_empty,
            matches=result.matches,
            differences=result.differences,
        )
    )
    _check(len(data) <= LIMIT)
    return data


def _array(value: Any, limit: int) -> tuple[Any, ...]:
    _check(type(value) is list and len(value) <= limit)
    return tuple(value)


def _rows(value: Any) -> tuple[Row, ...]:
    rows = []
    for item in _array(value, 1025):
        _check(type(item) is list and len(item) == 3)
        rows.append((item[0], _array(item[1], 64), _array(item[2], 64)))
    return tuple(rows)


def replay(data: bytes, trusted_digest: str) -> Comparison:
    """Authenticate exact bytes and recompute the diagnostic without executing kit code.

    The caller must obtain the digest separately. This does not establish the
    provenance, conversion, independent acquisition or completeness of the rows.
    """
    _check(
        type(data) is bytes
        and len(data) <= LIMIT
        and type(trusted_digest) is str
        and sha256_hex(data) == trusted_digest
    )
    try:
        obj = loads_strict(data)
    except ValidationError:
        raise ValidationError("Invalid projection JSON.", code="projection_invalid") from None
    _check(
        type(obj) is dict
        and set(obj)
        == {
            "schema",
            "frame",
            "primary",
            "secondary",
            "names",
            "units",
            "sources",
            "fields",
            "allow_empty",
            "matches",
            "differences",
        }
        and obj["schema"] == _SCHEMA
    )
    left, right = _rows(obj["primary"]), _rows(obj["secondary"])
    fields = obj["fields"]
    rebuilt = record(
        _array(obj["frame"], 1025),
        left,
        right,
        names=_array(obj["names"], 64),
        units=_array(obj["units"], 64),
        sources=tuple(_array(x, 2) for x in _array(obj["sources"], 1024)),
        fields=fields,
        allow_empty=obj["allow_empty"],
    )
    _check(data == rebuilt)
    # Cross-check equality directly on the second projection, independently of difference tests.
    target = right[0][2]
    matches = tuple(name for name, _, values in right[1:] if values[:fields] == target[:fields])
    differences = tuple(
        tuple(target[i] - values[i] for i in range(len(target))) for _, _, values in right[1:]
    )
    _check(
        canonical_json_bytes([matches, differences])
        == canonical_json_bytes([obj["matches"], obj["differences"]])
    )
    return Comparison(matches, differences)
