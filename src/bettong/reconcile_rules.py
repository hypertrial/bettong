"""Private, exact reconciliation of one declared group of integer records."""

import re
from collections import Counter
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


def evaluate(
    declared: dict[str, Any],
    rows: list[tuple[str, str]],
    reports: list[str],
    checker: Path,
    checker_sha256: str,
    *,
    cached: dict[str, Any] | None = None,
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
    decision = decide(rules, method, values, timeout_seconds=30) if cached is None else cached["decision"]
    if not check_decision(rules, method, values, decision):
        raise ValueError("decision failed its internal check")
    lines = list(checker_questions(rules, method, values, decision))
    expected_lines = sum(
        part["certificate"] is not None
        for entry in decision["readings"]
        for part in (entry, entry["wider"])
        if part is not None
    )
    if len(lines) != expected_lines or (decision["verdict"] in ("SAT", "UNSAT") and not lines):
        raise ValueError("decision proof questions do not match")
    try:
        if file_sha256(checker) != checker_sha256:
            raise ValueError("checker digest mismatch")
        if (
            cached is None
            and lines
            and check_lines([str(checker.resolve())], 60, lines) != [True] * len(lines)
        ):
            raise ValueError("checker rejected proof")
        if file_sha256(checker) != checker_sha256:
            raise ValueError("checker digest mismatch")
    except CheckerTimeout:
        raise BlockedError("Proof deadline expired.", code="reconciliation_timeout") from None
    except OSError:
        raise BlockedError("Proof checker unavailable.", code="redecider_missing") from None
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
    return {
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
