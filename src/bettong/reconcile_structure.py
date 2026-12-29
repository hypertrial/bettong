"""Bounded, value-free structure discovery for local JSON sources."""

import json
import re
from pathlib import Path
from typing import Any

from bettong import reconcile, reconcile_balance
from bettong.canonical import sha256_hex
from bettong.errors import BlockedError, ValidationError
from bettong.reconcile_json import _Number

_MAX_BYTES = 2 << 20
_MAX_FILES = 32
_MAX_DEPTH = 16
_MAX_NODES = 100_000
_MAX_PATHS = 2_048
_MAX_OUTPUT = 20_000
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.json\Z")


def _limit() -> BlockedError:
    return BlockedError("Structure discovery limit reached.", code="budget_exceeded")


def structure(names: list[str]) -> dict[str, Any]:
    """Return field shapes, never source values or inferred scientific claims.

    A null path component denotes any array element. Missing denotes either an
    absent field in an observed object or an unavailable ancestor in a file.
    File indices refer to the ordered files list. Inputs are read from cwd.
    """
    if (
        not isinstance(names, list)
        or not 1 <= len(names) <= _MAX_FILES
        or any(type(n) is not str or not _NAME.fullmatch(n) for n in names)
        or len({n.casefold() for n in names}) != len(names)
    ):
        raise ValidationError("Invalid structure discovery input.", code="reconciliation_invalid")

    # Aggregate by field path, retaining no row values in the result.
    files = []
    per_file: list[dict[tuple[Any, ...], set[str]]] = []
    missing_per_file: list[set[tuple[Any, ...]]] = []
    total_bytes = nodes = 0
    all_paths: set[tuple[Any, ...]] = set()
    for name in names:
        raw = reconcile._read(Path(name), _MAX_BYTES - total_bytes)
        total_bytes += len(raw)
        try:
            root = reconcile_balance._decode(raw)
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            raise ValidationError(
                "Invalid structure discovery input.", code="reconciliation_invalid"
            ) from None
        files.append({"name": name, "sha256": sha256_hex(raw)})
        shapes: dict[tuple[Any, ...], set[str]] = {}
        # For each object path retain the union and intersection of its keys.
        keys: dict[tuple[Any, ...], tuple[set[str], set[str]]] = {}
        stack: list[tuple[tuple[Any, ...], Any]] = [((), root)]
        while stack:
            path, value = stack.pop()
            nodes += 1
            if nodes > _MAX_NODES or len(path) > _MAX_DEPTH:
                raise _limit()
            all_paths.add(path)
            if len(all_paths) > _MAX_PATHS:
                raise _limit()
            if isinstance(value, dict):
                kind = "object" if value else "empty_object"
                current = set(value)
                if path in keys:
                    union, intersection = keys[path]
                    union.update(current)
                    intersection.intersection_update(current)
                else:
                    keys[path] = (current.copy(), current.copy())
                for key, child in value.items():
                    if len(key) > 128:
                        raise _limit()
                    stack.append((path + (key,), child))
            elif isinstance(value, list):
                kind = "array" if value else "empty_array"
                stack.extend((path + (None,), child) for child in value)
            elif value is None:
                kind = "null"
            elif type(value) is bool:
                kind = "boolean"
            elif isinstance(value, _Number):
                kind = "number"
            else:
                kind = "string"
            shapes.setdefault(path, set()).add(kind)
        missing = {
            path + (key,) for path, (union, intersection) in keys.items() for key in union - intersection
        }
        per_file.append(shapes)
        missing_per_file.append(missing)

    result_paths = []
    for path in sorted(all_paths, key=lambda p: json.dumps(p, ensure_ascii=True)):
        types = sorted({t for s in per_file for t in s.get(path, set())})
        absent = []
        variants = []
        for index, shapes in enumerate(per_file):
            present = shapes.get(path, set())
            # Propagate missing and container variants down the path.
            unavailable = not present
            for depth in range(1, len(path) + 1):
                prefix = path[:depth]
                parent = shapes.get(prefix[:-1], set())
                expected = "array" if prefix[-1] is None else "object"
                if prefix in missing_per_file[index] or parent - {expected}:
                    unavailable = True
            if unavailable:
                absent.append(index)
            if present and present != set(types):
                variants.append({"file": index, "types": sorted(present)})
        item: dict[str, Any] = {"path": list(path), "types": types}
        if absent:
            item["missing"] = absent
        if variants:
            item["variants"] = variants
        result_paths.append(item)
    result = {"files": files, "paths": result_paths}
    if len(json.dumps(result, ensure_ascii=True, allow_nan=False).encode()) > _MAX_OUTPUT:
        raise _limit()
    return result
