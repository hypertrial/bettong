"""Deterministic contradiction review during a checked hourly replay."""

import hashlib
import sqlite3
import time
from bisect import insort
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bettong.stream_review import HistoricalRows

from bettong import review
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.contracts import reading_bases
from bettong.stream import _CLAIMS, _require

Row = dict[str, Any]
Key = tuple[str, str]


def scratch_bytes(contradictions: int) -> int:
    """Cap the private index. Each contradiction has at most two non-sample memberships."""
    _require(type(contradictions) is int and contradictions >= 0)
    return (1 + contradictions // 16 + 16) * 4096


class Selection:
    """Keep at most 100 ranked entries per category and only member hashes on disk."""

    def __init__(self, contract: Mapping[str, Any], path: Path, contradictions: int, deadline: float):
        self.bases = {k: sorted(v.values()) for k, v in reading_bases(contract).items()}
        _require(set(self.bases) == set(_CLAIMS) and all(len(b) == 1 for b in self.bases.values()))
        self.expected = contradictions
        self.seen = 0
        self.history: HistoricalRows | None = None
        self.deadline = deadline
        self.counts: Counter[Key] = Counter()
        self.best: dict[Key, list[tuple[str, str, Row, Row]]] = defaultdict(list)
        # Private disposable scratch, never a database opened from an investigation.
        cap = scratch_bytes(contradictions) // 4096
        path.touch(mode=0o600, exist_ok=False)
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("PRAGMA page_size=4096")
            _require(self.db.execute(f"PRAGMA max_page_count={cap}").fetchone() == (cap,))
            self.db.execute("PRAGMA journal_mode=OFF")
            self.db.execute("PRAGMA cache_size=-4096")
            self.db.execute(
                "CREATE TABLE members (category INTEGER, id BLOB, PRIMARY KEY(category, id)) WITHOUT ROWID"
            )
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _category(key: Key) -> int:
        return 2 * _CLAIMS.index(key[0]) + ("fits_wider", "with_gaps").index(key[1])

    def part(self, directory: Path, artifact: Path, result: Row) -> None:
        from bettong import stream_review

        records = (
            stream_review.records(directory, artifact, result, self.deadline, history=self.history)
            if self.history is not None
            else stream_review.records(directory, artifact, result, self.deadline)
        )
        row_cache: dict[tuple[Any, ...], bytes] = {}
        for record in records:
            self.seen += 1
            _require(self.seen <= self.expected and time.monotonic() < self.deadline)
            unit = record["subject"]["ref"]
            claim = record["subject"]["grain"]["claim_id"]
            bases = self.bases[claim]
            rows = review._encoded_rows(record, row_cache)
            encoded_bases = canonical_json_bytes(bases)
            suffix = b"," + canonical_json_bytes(unit) + b"," + rows + b"]"
            selection = hashlib.sha256(b"[" + encoded_bases + suffix).hexdigest()
            rows_hash = hashlib.sha256(rows).hexdigest()
            flags = loads_strict(record["derivation"]["payload"])["review"]
            _require(all(flag in ("fits_wider", "with_gaps") for flag in flags))
            for reason in flags or ["sample"]:
                key = claim, reason
                entry = {
                    "entry": hashlib.sha256(
                        b"[" + canonical_json_bytes(reason) + b"," + encoded_bases + suffix
                    ).hexdigest(),
                    "reason": reason,
                    "claim": claim,
                    "bases": bases,
                    "unit": unit,
                    "rows": rows_hash,
                    "group": 0,
                    "members": None,
                }
                self.counts[key] += 1
                if reason != "sample":
                    self.db.execute(
                        "INSERT INTO members VALUES (?,?)",
                        (self._category(key), bytes.fromhex(entry["entry"])),
                    )
                top = self.best[key]
                insort(top, (selection, entry["entry"], entry, record))
                if len(top) > (20 if reason == "sample" else 100):
                    top.pop()

    def _members(self, key: Key) -> Iterator[str]:
        cursor = self.db.execute(
            "SELECT id FROM members WHERE category = ? ORDER BY id", (self._category(key),)
        )
        previous = b""
        seen = 0
        for (member,) in cursor:
            if seen % 4096 == 0:
                _require(time.monotonic() < self.deadline)
            _require(isinstance(member, bytes) and len(member) == 32 and previous < member)
            seen += 1
            previous = member
            yield member.hex()
        _require(seen == self.counts[key])

    def entries(self) -> list[Row]:
        _require(self.seen == self.expected)
        result: list[Row] = []
        for key, count in sorted(self.counts.items()):
            claim, reason = key
            grouped = reason != "sample" and count > 100
            limit = 20 if grouped or reason == "sample" else count
            result.extend(entry for _, _, entry, _ in self.best[key][:limit])
            if grouped:
                membership = review._membership(reason, self._members(key))
                bases = self.bases[claim]
                group = review._entry(reason, claim, bases, None, None, count, membership)
                group["entry"] = digest_of([reason, bases, None, None, membership])
                result.append(group)
        unique: dict[str, Row] = {}
        for entry in sorted(result, key=lambda item: (item["claim"], item["reason"], item["entry"])):
            unique.setdefault(entry["entry"], entry)
        _require(time.monotonic() < self.deadline)
        return deepcopy(list(unique.values()))

    def selected_records(self, entries: list[Row]) -> list[Row]:
        """Return bounded source records for precisely the current selected entries."""
        expected = self.entries()
        _require(len(entries) == len(expected))
        by_id = {entry["entry"]: entry for entry in entries}
        _require(len(by_id) == len(entries) and by_id == {entry["entry"]: entry for entry in expected})
        retained: dict[tuple[str, str], Row] = {}
        found: set[str] = set()
        wanted = {entry["entry"]: entry for entry in entries if entry["unit"] is not None}
        for top in self.best.values():
            for _, entry_id, entry, record in top:
                _require(time.monotonic() < self.deadline)
                if entry_id not in wanted or entry != wanted[entry_id]:
                    continue
                claim = record["subject"]["grain"]["claim_id"]
                unit = record["subject"]["ref"]
                rows = review._rows(record)
                _require(
                    entry["claim"] == claim
                    and entry["unit"] == unit
                    and entry["rows"] == digest_of(rows)
                    and entry == review._entry(entry["reason"], claim, self.bases[claim], unit, rows)
                )
                key = claim, unit
                _require(key not in retained or retained[key] == record)
                retained[key] = record
                found.add(entry_id)
        _require(found == set(wanted) and time.monotonic() < self.deadline)
        return [deepcopy(retained[key]) for key in sorted(retained)]
