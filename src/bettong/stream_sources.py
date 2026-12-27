"""Explicit synthetic sparse source descriptions; ordinary sources use their usual path."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong import stream
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.store import Store
from bettong.stream_csv import _daily_file

_PART = re.compile(r"p[0-9]{6}\Z")
_MAX_PATCH = 1_000_000
_MAX_FILE = 128_000_000


def _require(value: object) -> None:
    stream._require(value)


@dataclass(frozen=True)
class Source:
    table: str
    part: str
    units: int
    base: str
    target: str
    patch: str
    size: int
    selected: str | None

    def budget(self) -> int:
        """Reservation including destination allocation, metadata and bounded staging."""
        return ((self.size + 4095) // 4096) * 4096 + 65536 + 32 * 1024 * 1024

    def _patch(self, store: Store, deadline: float) -> bytes:
        path = store._object("assets", self.patch + ".json")
        with _daily_file(path, self.patch, deadline) as handle:
            _require(0 < os.fstat(handle.fileno()).st_size <= _MAX_PATCH)
            data = handle.read(_MAX_PATCH + 1)
            _require(len(data) <= _MAX_PATCH and hashlib.sha256(data).hexdigest() == self.patch)
            obj = loads_strict(data)
            fields = {
                "schema",
                "table",
                "part",
                "base",
                "target",
                "base_size",
                "target_size",
                "units",
                "arrow",
                "metadata",
                "edits",
            }
            _require(type(obj) is dict and set(obj) == fields and canonical_json_bytes(obj) == data)
            _require(type(obj["base_size"]) is int and 0 < obj["base_size"] <= _MAX_FILE)
            _require(type(obj["arrow"]) is str and 0 < len(obj["arrow"]) <= 64)
            _require(type(obj["metadata"]) is str and len(obj["metadata"]) <= 12000)
            metadata = base64.b64decode(obj["metadata"], validate=True)
            _require(len(metadata) <= 8192 and base64.b64encode(metadata).decode("ascii") == obj["metadata"])
            edits = obj["edits"]
            _require(
                type(edits) is list
                and len(edits) <= self.units // 100
                and (self.table == "hourly" or not edits)
            )
            if self.table == "hourly":
                _require(len(edits) * 100 == self.units)
            last = -1
            for edit in edits:
                _require(
                    type(edit) is list
                    and len(edit) == 2
                    and type(edit[0]) is int
                    and last < edit[0] < self.units
                )
                _require(
                    type(edit[1]) is str
                    and re.fullmatch(r"(?:0|[1-9][0-9]*)\.[0-9]", edit[1])
                    and len(edit[1]) <= 20
                )
                last = edit[0]
            _require(obj.get("schema") == "bettong.synthetic-delta/1")
            _require(obj.get("base") == self.base and obj.get("target") == self.target)
            _require(obj.get("table") == self.table and obj.get("part") == self.part)
            _require(type(obj.get("units")) is int and obj["units"] == self.units)
            _require(type(obj.get("target_size")) is int and obj["target_size"] == self.size)
        return data

    def check(self, store: Store, deadline: float) -> None:
        """Authenticate the retained base and its canonical patch."""
        _require(time.monotonic() < deadline)
        path = store._object("raw", self.base)
        _require(stream._digest(path, _MAX_FILE) == self.base)
        metadata = loads_strict(self._patch(store, deadline))
        _require(path.lstat().st_size == metadata["base_size"])
        _require(time.monotonic() < deadline)

    def stage(self, store: Store, path: Path, deadline: float, reserve: Callable[[int], None]) -> None:
        """Reconstruct a private exclusive destination from the authenticated source."""
        from bettong.stream_delta import reconstruct

        self.check(store, deadline)
        data = self._patch(store, deadline)
        calls: list[int] = []

        def bounded(amount: int) -> None:
            _require(type(amount) is int and 0 < amount <= self.budget() and not calls)
            calls.append(amount)
            reserve(self.budget())

        reconstruct(
            store._object("raw", self.base),
            data,
            path,
            trusted_patch=self.patch,
            table=self.table,
            part=self.part,
            base_sha=self.base,
            target_sha=self.target,
            units=self.units,
            deadline=deadline,
            reserve=bounded,
            selected_sha=self.selected,
        )
        _require(len(calls) == 1)
        self.check(store, deadline)
        _require(stream._digest(path, self.size) == self.target and path.lstat().st_size == self.size)
        _require(time.monotonic() < deadline)


def describe(
    original: dict[str, Any], corrected: dict[str, Any], selection: dict[str, Any], delta: dict[str, Any]
) -> dict[str, Source]:
    """Bind paired, validated inventories and a frozen selection to synthetic patches."""
    for inv in (original, corrected):
        _require(type(inv) is dict and set(inv) == {"schema", "parts", "rows", "units"})
        _require(
            inv["schema"] == "bettong.hourly-inventory/1" and type(inv["parts"]) is list and inv["parts"]
        )
    _require(
        type(selection) is dict and set(selection) == {"schema", "seed", "original", "corrected", "parts"}
    )
    _require(
        selection["schema"] == "bettong.changed-sites/1"
        and type(selection["seed"]) is int
        and selection["seed"] == 0xC011EC7
    )
    _require(selection["original"] == digest_of(original) and selection["corrected"] == digest_of(corrected))
    _require(type(delta) is dict and set(delta) == {"schema", "original", "corrected", "selection", "parts"})
    _require(
        delta["schema"] == "bettong.synthetic-sources/1"
        and delta["original"] == digest_of(original)
        and delta["corrected"] == digest_of(corrected)
        and delta["selection"] == digest_of(selection)
    )
    _require(type(selection["parts"]) is list and type(delta["parts"]) is list)
    _require(
        len(original["parts"]) == len(corrected["parts"]) == len(selection["parts"]) == len(delta["parts"])
    )
    result: dict[str, Source] = {}
    seen: set[str] = set()
    total = 0
    previous = ""
    for i, (a, b, chosen, entry) in enumerate(
        zip(original["parts"], corrected["parts"], selection["parts"], delta["parts"], strict=True), 1
    ):
        fields = {"part", "first", "last", "rows", "units", "frame", "daily", "hourly"}
        _require(type(a) is dict and type(b) is dict and set(a) == fields and set(b) == fields)
        part = a["part"]
        _require(type(part) is str and _PART.fullmatch(part) and part == f"p{i:06d}")
        _require(all(a[k] == b[k] for k in ("part", "first", "last", "rows", "units", "frame")))
        n = a["units"]
        _require(
            type(n) is int
            and 0 < n <= 100_000
            and n % 100 == 0
            and type(a["rows"]) is int
            and a["rows"] == 24 * n
            and stream._hash(a["frame"])
        )
        _require(type(a["first"]) is str and type(a["last"]) is str and previous < a["first"] <= a["last"])
        previous = a["last"]
        _require(
            type(chosen) is dict
            and set(chosen) == {"part", "count", "sha256"}
            and chosen["part"] == part
            and type(chosen["count"]) is int
            and chosen["count"] * 100 == n
            and stream._hash(chosen["sha256"])
        )
        _require(type(entry) is dict and set(entry) == {"part", "daily", "hourly"} and entry["part"] == part)
        for table in ("daily", "hourly"):
            x, y, item = a[table], b[table], entry[table]
            _require(
                type(x) is dict
                and type(y) is dict
                and set(x) == set(y) == {"id", "sha256"}
                and type(x["id"]) is str
                and x["id"]
                and x["id"] == y["id"]
            )
            _require(
                type(item) is dict
                and set(item) == {"patch", "size"}
                and type(item["size"]) is int
                and 0 < item["size"] <= _MAX_FILE
            )
            base, target, patch = x["sha256"], y["sha256"], item["patch"]
            _require(
                all(stream._hash(h) for h in (base, target, patch))
                and len({base, target, patch}) == 3
                and not ({base, target, patch} & seen)
            )
            seen.update((base, target, patch))
            result[target] = Source(
                table,
                part,
                n,
                base,
                target,
                patch,
                item["size"],
                chosen["sha256"] if table == "hourly" else None,
            )
        total += n
    for inv in (original, corrected):
        _require(
            type(inv["units"]) is int
            and inv["units"] == total
            and type(inv["rows"]) is int
            and inv["rows"] == total * 24
        )
    return result
