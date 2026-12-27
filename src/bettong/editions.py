"""Bounded, data-only outer comparison of two frozen report editions."""

import re
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict, sha256_hex
from bettong.errors import ValidationError

_LIMIT = 8 * 1024 * 1024
_PIN = re.compile("[0-9a-f]{64}")


def _require(ok: bool) -> None:
    if not ok:
        raise ValidationError("Invalid edition plan, reader data or receipt.", code="editions_invalid")


def _read(data: bytes) -> Any:
    _require(type(data) is bytes and len(data) <= _LIMIT)
    try:
        obj = loads_strict(data)
        _require(canonical_json_bytes(obj) == data)
    except ValidationError:
        raise ValidationError("Invalid edition encoding.", code="editions_invalid") from None
    return obj


def _pin(data: bytes, digest: str) -> None:
    _require(
        type(data) is bytes and len(data) <= _LIMIT and type(digest) is str and sha256_hex(data) == digest
    )


def _label(x: Any) -> bool:
    return type(x) is str and 1 <= len(x) <= 128 and x.isprintable() and bool(x.strip())


def _labels(xs: Any, low: int, high: int) -> None:
    _require(type(xs) is list and low <= len(xs) <= high and all(map(_label, xs)) and len(set(xs)) == len(xs))


def _validate(plan: Any, readers: Any) -> None:
    _require(
        type(plan) is dict and set(plan) == {"schema", "editions", "sources", "fields", "components", "frame"}
    )
    _require(plan["schema"] == "bettong.editions.plan.v1")
    _labels(plan["editions"], 2, 2)
    _labels(plan["fields"], 1, 64)
    _labels(plan["components"], 1, 16)
    sources, frame = plan["sources"], plan["frame"]
    _require(type(sources) is list and len(sources) == 2 and type(frame) is list and 1 <= len(frame) <= 1024)
    _require(type(readers) is list and len(readers) == 2)
    for inventory, rows in zip(sources, readers, strict=True):
        _require(
            type(inventory) is list
            and 1 <= len(inventory) <= 1024
            and type(rows) is list
            and len(rows) <= 1024
        )
        for source in inventory:
            _require(
                type(source) is list
                and len(source) == 2
                and type(source[1]) is str
                and _PIN.fullmatch(source[1]) is not None
            )
        _labels([source[0] for source in inventory], 1, 1024)
    seen: set[tuple[str, ...]] = set()
    width = 0
    offsets = [0, 0]
    for item in frame:
        _require(type(item) is list and len(item) == 3)
        key = item[0]
        _require(type(key) is list and 1 <= len(key) <= 16 and all(map(_label, key)))
        width = width or len(key)
        _require(len(key) == width and tuple(key) not in seen)
        seen.add(tuple(key))
        for side, ids in enumerate(item[1:]):
            _labels(ids, 0, 1024)
            rows = readers[side]
            for occurrence in ids:
                _require(offsets[side] < len(rows))
                row = rows[offsets[side]]
                offsets[side] += 1
                _require(type(row) is list and len(row) == 3 and row[:2] == [key, occurrence])
                _require(type(row[2]) is list and len(row[2]) == len(plan["fields"]))
                for cells in row[2]:
                    _require(type(cells) is list and len(cells) == len(plan["components"]))
                    _require(all(x is None or (type(x) is str and len(x) <= 640) for x in cells))
    _require(offsets == [len(rows) for rows in readers])


def _compute(plan: Any, primary: Any, secondary: Any) -> tuple[dict[str, Any], ...]:
    _validate(plan, primary)
    _validate(plan, secondary)
    _require(primary == secondary)
    results = []
    i = j = 0
    for key, old, new in plan["frame"]:
        a, b = len(old), len(new)
        changes: list[list[int]] = []
        if max(a, b) > 1:
            status = "ambiguous"
        elif a and b:
            status = "paired"
            for f, (before, after) in enumerate(zip(primary[0][i][2], primary[1][j][2], strict=True)):
                changes.extend([f, c] for c, (x, y) in enumerate(zip(before, after, strict=True)) if x != y)
        else:
            status = "earlier_only" if a else "later_only" if b else "empty"
        results.append(dict(key=key, counts=[a, b], status=status, changes=changes))
        i += a
        j += b
    return tuple(results)


def record(plan: bytes, plan_digest: str, primary: bytes, secondary: bytes) -> bytes:
    """Verify a frozen plan and both complete reader projections before comparing."""
    _pin(plan, plan_digest)
    spec, left, right = _read(plan), _read(primary), _read(secondary)
    results = _compute(spec, left, right)
    data = canonical_json_bytes(
        dict(
            schema="bettong.editions.receipt.v1",
            plan=spec,
            primary=left,
            secondary=right,
            results=results,
        )
    )
    _require(len(data) <= _LIMIT)
    return data


def replay(receipt: bytes, digest: str, plan_digest: str) -> tuple[dict[str, Any], ...]:
    """Recompute each result against separate trusted receipt and plan digests."""
    _pin(receipt, digest)
    obj = _read(receipt)
    _require(type(obj) is dict and set(obj) == {"schema", "plan", "primary", "secondary", "results"})
    _require(obj["schema"] == "bettong.editions.receipt.v1")
    _pin(canonical_json_bytes(obj["plan"]), plan_digest)
    results = _compute(obj["plan"], obj["primary"], obj["secondary"])
    _require(canonical_json_bytes(results) == canonical_json_bytes(obj["results"]))
    return results
