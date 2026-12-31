"""Private, exact reconciliation of one declared group of integer records."""

import re
import time
from collections import Counter
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

from bettong.canonical import file_sha256
from bettong.errors import BlockedError
from bettong.exact import parse_rational
from bettong.leanbridge import CheckerTimeout, check_lines
from bettong.rules import check_decision, checker_questions, compile_rules, decide

_INTEGER = re.compile(r"-?[0-9]+\Z")


METHODS = ("sum", "count", "mean", "min", "max")


def declaration(ids: list[str], basis: str, method: str = "sum") -> dict[str, Any]:
    """Declare the population and exact sum, citing the source of exactness."""
    if any(type(i) is not str or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("IDs must be nonempty and distinct")
    if type(basis) is not str or not basis.strip():
        raise ValueError("an exactness basis is required")
    if method not in METHODS:
        raise ValueError("unsupported operation")
    number = {"kind": "number", "unit": "items", "whole": True, "missing": [""]}
    exact = {"radius": {"constant": "0"}, "exact_because": basis}
    uses = {"reported.total": exact}
    if method != "count":
        uses["records.amount"] = exact
    return {
        "tables": [
            {
                "id": "reported",
                "role": "reported",
                "description": "Reported total",
                "key": [],
                "fields": [{"id": "total", "meaning": "Reported value", **number, "whole": method != "mean"}],
            },
            {
                "id": "records",
                "role": "record",
                "description": "Group records",
                "row_unit": "items",
                "key": ["id"],
                "fields": [
                    {"id": "id", "kind": "text", "meaning": "Record ID", "missing": [""]},
                    {"id": "amount", "meaning": "Record amount", **number},
                ],
            },
        ],
        "claims": [
            {
                "id": method,
                "description": f"Reported value equals record {method}",
                "population_id": "groups",
                "check": "linear",
                "expect": {"records": {"keys": [[i] for i in sorted(ids)]}},
                "readings": [
                    {
                        "id": "exact",
                        "description": f"Exact {method}",
                        "uses": uses,
                        "unknowns": {},
                        "equations": [
                            {
                                "left": [{"field": "reported.total"}],
                                "is": "=",
                                "right": [{method: "records" if method == "count" else "records.amount"}],
                            }
                        ],
                    }
                ],
            }
        ],
    }


_BATCH_BYTES = 512 << 10
_BATCH_QUESTIONS = 64


class ProofBatch:
    """Collect ordered claims for one calculation. Never seal before finish succeeds."""

    def __init__(self, checker: Path, digest: str, deadline: float) -> None:
        self.checker, self.digest, self.deadline = checker, digest, deadline
        self.claims: list[dict[str, Any]] = []

    def add(self, result: dict[str, Any]) -> dict[str, Any]:
        if result["questions"]:
            result["proof"] = "pending"
            self.claims.append(result)
        return result

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise BlockedError("Time limit reached.", code="budget_exceeded")
        return seconds

    def finish(self, check: Callable[[list[str], float, list[bytes]], list[bool]] | None = None) -> None:
        run = check or check_lines
        frames: list[bytes] = []
        size = 0

        def flush() -> None:
            try:
                if file_sha256(self.checker) != self.digest:
                    raise ValueError("checker digest mismatch")
                if frames:
                    answers = run(
                        [str(self.checker.resolve()), "--batch-v1"], min(60, self.remaining()), frames
                    )
                    if len(answers) != len(frames) or any(answer is not True for answer in answers):
                        raise ValueError("checker rejected proof")
                if file_sha256(self.checker) != self.digest:
                    raise ValueError("checker digest mismatch")
                self.remaining()
            except CheckerTimeout:
                raise BlockedError("Proof deadline expired.", code="reconciliation_timeout") from None
            except OSError:
                raise BlockedError("Proof checker unavailable.", code="redecider_missing") from None

        for i, claim in enumerate(self.claims):
            for j, question in enumerate(claim["questions"]):
                frame = f"{i}.{j}\t{question}".encode()
                if any(c in question for c in "\n\r\t") or len(frame) + 1 > _BATCH_BYTES:
                    raise BlockedError("Invalid or oversized question.", code="budget_exceeded")
                if len(frames) == _BATCH_QUESTIONS or size + len(frame) + 1 > _BATCH_BYTES:
                    flush()
                    frames, size = [], 0
                frames.append(frame)
                size += len(frame) + 1
        flush()
        for claim in self.claims:
            claim["proof"] = "accepted"


def evaluate(
    declared: dict[str, Any],
    rows: list[tuple[str, str]],
    reports: list[str],
    checker: Path,
    checker_sha256: str,
    *,
    cached: dict[str, Any] | None = None,
    batch: ProofBatch | None = None,
) -> dict[str, Any]:
    """Check one group against its declaration and its independently checked certificates."""
    rules = compile_rules(**declared)
    method = declared["claims"][0]["id"]
    expected = [key[0] for key in declared["claims"][0]["expect"]["records"]["keys"]]
    counts = Counter(key for key, _ in rows)
    duplicates = sorted(key for key, count in counts.items() if count > 1)
    missing = sorted(set(expected) - counts.keys())
    extra = sorted(counts.keys() - set(expected))

    def integer_text(value: str) -> str:
        # The rule reader supports fractions and decimals; this diagnostic accepts only integer tokens.
        return value if value == "" or _INTEGER.fullmatch(value) else "invalid-integer"

    values = {
        "reported": [{"total": value if method == "mean" else integer_text(value)} for value in reports],
        "records": [{"id": key, "amount": integer_text(value)} for key, value in rows],
    }
    proofs = batch or ProofBatch(checker, checker_sha256, time.monotonic() + 120)
    decision = (
        decide(rules, method, values, timeout_seconds=min(30, proofs.remaining()))
        if cached is None
        else cached["decision"]
    )
    if not check_decision(rules, method, values, decision):
        raise ValueError("decision failed its internal check")
    lines = list(checker_questions(rules, method, values, decision, folded=True))
    expected_lines = sum(
        part["certificate"] is not None
        for entry in decision["readings"]
        for part in (entry, entry["wider"])
        if part is not None
    )
    if len(lines) != expected_lines or (decision["verdict"] in ("SAT", "UNSAT") and not lines):
        raise ValueError("decision proof questions do not match")
    difference = None
    recomputed = None
    if decision["verdict"] in ("SAT", "UNSAT"):
        # Cross-check the sealed arithmetic with a direct calculation over every occurrence.
        if method == "count":
            actual = Fraction(len(rows))
        else:
            amounts = [int(amount) for _, amount in rows]
            if method == "mean":
                actual = Fraction(sum(amounts), len(amounts))
            elif method == "sum":
                actual = Fraction(sum(amounts))
            else:
                actual = Fraction((min if method == "min" else max)(amounts))
        recomputed = str(actual)
        difference = str(actual - parse_rational(reports[0]))
        if (difference == "0") != (decision["verdict"] == "SAT"):
            raise ValueError("arithmetic disagrees with decision")
    result = {
        "verdict": decision["verdict"],
        "reason": decision["reason"],
        "proof": "accepted" if lines else "inapplicable",
        "difference": difference,
        "recomputed": recomputed,
        "duplicates": duplicates,
        "missing": missing,
        "extra": extra,
        "decision": decision,
        "questions": [line.decode("utf-8") for line in lines],
    }
    if cached is None:
        proofs.add(result)
    if batch is None:
        proofs.finish()
    return result
