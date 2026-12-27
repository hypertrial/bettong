"""Bounded certificate allocation for the fixed 24-hour profile.

The checker allocation is independent of both random reference selection and
investigation review. In frozen source order take the first 10,000 UNSAT
units per claim and the first 10,000 other units with at least one SAT claim.
Check every contradiction's wider result and each SAT claim on an other unit.
A failed or unsupported check aborts the entire sample, without replacement.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.engine import Engine, installed_proof
from bettong.leanbridge import check_lines, check_program
from bettong.stream import _require
from bettong.stream_certificates import questions

_LIMIT = 10000
_CLAIMS = ("daily-max", "daily-mean")


def regression_coverage(records: list[dict[str, Any]]) -> dict[str, int]:
    """Refuse omitted questions before sending worked or golden records to ask_second."""
    ordinary = wider = 0
    for record in records:
        decision = loads_strict(record["derivation"]["payload"])
        _require(len(decision["readings"]) == 1)
        reading = decision["readings"][0]
        _require(reading["id"] == "kept-hours")
        verdict = decision["verdict"]
        _require(record["verdict"] in (verdict, "UNAVAILABLE"))
        if verdict == "UNKNOWN":
            _require(
                reading["result"] == "undecided"
                and reading["reason"]
                in (
                    "missing_value",
                    "missing_key",
                    "repeated_key",
                    "unexpected_records",
                    "no_records",
                    "unlisted_code",
                    "nothing_selected",
                    "no_row",
                    "repeated_row",
                    "not_a_number",
                )
            )
            _require(reading["certificate"] is None and reading["wider"] is None)
            continue
        _require(verdict in ("SAT", "UNSAT") and reading["certificate"] is not None)
        _require(reading["result"] == ("fits" if verdict == "SAT" else "fails"))
        ordinary += 1
        outer = reading["wider"]
        if verdict == "UNSAT":
            _require(
                isinstance(outer, dict)
                and outer["result"] in ("fits", "fails")
                and outer["certificate"] is not None
            )
            wider += 1
        else:
            _require(outer is None)
    return {"cases": len(records), "ordinary": ordinary, "wider": wider}


class CertificateChecks:
    def __init__(
        self, engine: Engine, deadline: float, *, charge: Callable[[int], None] | None = None
    ) -> None:
        self.charge = charge
        self.engine = engine
        self.deadline = deadline
        self.proof = installed_proof(engine)
        self.command = [str(engine.path.with_name("bettong-check"))]
        self.contradictions = [0, 0]
        self.other = 0
        self.attempted = [0, 0]
        self.completed = [0, 0]
        self.checked = 0
        self.pending: list[tuple[int, bytes]] = []
        self.size = 0
        self.chosen = hashlib.sha256()
        self.payload = hashlib.sha256()

    def allocate(self, first: bytes, second: bytes) -> tuple[int, ...]:
        if self.other == _LIMIT and self.contradictions == [_LIMIT, _LIMIT]:
            return ()
        lines = (first, second)
        failures = tuple(i for i, line in enumerate(lines) if b"\tUNSAT\t" in line)
        if failures:
            selected = tuple(i for i in failures if self.contradictions[i] < _LIMIT)
            for i in selected:
                self.contradictions[i] += 1
            return selected
        if self.other < _LIMIT:
            successes = tuple(i for i, line in enumerate(lines) if b"\tSAT\t" in line)
            if successes:
                self.other += 1
                return successes
        return ()

    def submit(
        self,
        unit: str,
        mean: str,
        maximum: str,
        hours: tuple[tuple[str, str, str], ...],
        result: tuple[bytes, bytes],
        indices: tuple[int, ...],
    ) -> None:
        _require(len(hours) == 24 and time.monotonic() < self.deadline)
        for index in indices:
            claim = _CLAIMS[index]
            self.chosen.update(canonical_json_bytes([unit, claim]) + b"\n")
            lines = questions(unit, mean, maximum, hours, claim, result[index])
            _require(len(lines) == (2 if b"\tUNSAT\t" in result[index] else 1))
            for question in lines:
                length = len(question) + 1
                _require(length <= 8 << 20 and b"\n" not in question)
                if self.size + length > 8 << 20 or len(self.pending) >= 1024:
                    self._flush()
                self.pending.append((index, question))
                self.size += length
                self.payload.update(question + b"\n")
                self.attempted[index] += 1

    def _flush(self) -> None:
        if not self.pending:
            return
        check_program(self.command, self.proof["checker"])
        if self.charge is not None:
            self.charge(len(self.pending))
        remaining = self.deadline - time.monotonic()
        _require(remaining > 0)
        answers = check_lines(self.command, min(120.0, remaining), [q for _, q in self.pending])
        _require(len(answers) == len(self.pending) and all(answers))
        check_program(self.command, self.proof["checker"])
        for index, _ in self.pending:
            self.completed[index] += 1
        self.checked += len(self.pending)
        self.pending.clear()
        self.size = 0

    def receipt(self) -> dict[str, Any]:
        self._flush()
        _require(self.attempted == self.completed and self.checked == sum(self.completed))
        _require(installed_proof(self.engine) == self.proof and time.monotonic() < self.deadline)
        return {
            "algorithm": "bettong.hourly-first-eligible/1",
            "checker": self.proof["checker"],
            "other_units": self.other,
            "selected": self.chosen.hexdigest(),
            "questions": self.payload.hexdigest(),
            "checked": self.checked,
            "by_claim": {
                name: {
                    "contradictions": self.contradictions[i],
                    "attempted": self.attempted[i],
                    "completed": self.completed[i],
                    "excluded": 0,
                }
                for i, name in enumerate(_CLAIMS)
            },
        }
