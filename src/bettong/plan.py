"""Compile declared rules to deterministic, data-independent engine plans.

These plans authorize no decisions. The frame, binaries and actual data must be
checked before execution. The same declared-field restriction applies to both radii.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from fractions import Fraction
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.documents import compile_contract
from bettong.errors import ValidationError
from bettong.rules import Rules, _Reading

DEFAULT_SLOW_PAIRS = 100_000
MAX_SLOW_PAIRS = 1_000_000
SEMANTICS = "bettong.arithmetic/1"
SCHEMA = "bettong.plan/1"


def classify(rules: Rules, reading: _Reading) -> str:
    """Return the first reason a well-formed reading requires the certified solver."""
    if len(reading.equations) != 1:
        return "joint_equations"
    if any(
        rules.tables[table].fields[name].whole and radius != ("constant", 0)
        for (table, name), radius in reading.radius.items()
    ):
        return "uncertain_whole"
    for name in sorted(reading.unknowns):
        value = reading.unknowns[name]
        if value.low is None or value.high is None:
            return "unbounded_unknown"
        if value.whole and (value.low != value.high or value.low.denominator != 1):
            return "uncertain_whole"
    # A filter may select the same physical cells as a different filter. Disjoint
    # names are sufficient, whereas comparing term syntax would not be.
    uses: Counter[tuple[str, str]] = Counter()
    extrema = set()
    for _, term in reading.equations[0][1]:
        for item in (term, *term.times):
            if item.table and item.name:
                cell = (item.table, item.name)
                uses[cell] += 1
                if item.kind in {"min", "max"}:
                    extrema.add(cell)
            if item.weight:
                uses[item.table, item.weight] += 1
    if any(uses[cell] > 1 for cell in extrema):
        return "shared_extreme"
    # The rules validator already rejects inexact factors and weights.
    return ""


def _encode(value: Any) -> Any:
    """Represent rational constants by two decimal integers, never binary floats."""
    if isinstance(value, Fraction):
        return [str(value.numerator), str(value.denominator)]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _encode(getattr(value, field.name))
            for field in fields(value)
            if field.name != "ranges"  # compile_plan refuses them
        }
    if isinstance(value, frozenset):
        return sorted(map(_encode, value), key=canonical_json_bytes)
    if isinstance(value, tuple | list):
        return [_encode(item) for item in value]
    if isinstance(value, Mapping):
        return {name: _encode(item) for name, item in value.items()}
    return value


def _reading_plan(rules: Rules, reading: _Reading) -> dict[str, Any]:
    return {
        "id": reading.id,
        "reason": classify(rules, reading),
        "tables": list(reading.tables),
        "radius": [[*cell, _encode(radius)] for cell, radius in sorted(reading.radius.items())],
        "unknowns": _encode(reading.unknowns),
        "equations": _encode(reading.equations),
        "tests": _encode(reading.tests),
        "assumed_exact": reading.assumed_exact,
    }


def _refuse(code: str, message: str) -> ValidationError:
    return ValidationError(message, code=code, next_action="Correct the declaration and compile again.")


def compile_plan(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and compile without opening data, documents, adapters or solvers.

    A contract with a tested_by table is refused (tested_by_unsupported).
    """
    validate_contract(contract)
    rules = compile_contract(contract)
    if any("tested_by" in table for table in contract["tables"]):
        raise _refuse("tested_by_unsupported", '"tested_by" needs the ordinary route.')
    limits = contract["extensions"].get("x_slow_pair_limits", {})
    if not isinstance(limits, dict) or limits.keys() - rules.claims.keys():
        raise _refuse("slow_limit_invalid", "Supply a map of declared slow claims to maximum pair counts.")
    claims = []
    for raw in contract["claims"]:
        name = raw["id"]
        claim = rules.claims[name]
        if not claim.readings:
            raise _refuse("lab_claim_unsupported", "Replace lab callbacks with declared rules.")
        if any(
            item.ranges
            for reading in claim.readings
            for _, terms in reading.equations
            for _, term in terms
            for item in (term, *term.times)
        ):
            raise _refuse("range_filter_unsupported", "Numeric filters need the ordinary route.")
        readings = [_reading_plan(rules, reading) for reading in claim.readings]
        reason = next((item["reason"] for item in readings if item["reason"]), "")
        limit = limits.get(name, DEFAULT_SLOW_PAIRS)
        if (not reason and name in limits) or type(limit) is not int or not 1 <= limit <= MAX_SLOW_PAIRS:
            raise _refuse("slow_limit_invalid", "A slow claim needs a positive limit of at most one million.")
        claims.append(
            {
                "id": name,
                "population": raw["population_id"],
                "route": "slow" if reason else "fast",
                "reason": reason,
                "max_pairs": limit if reason else None,
                "tables": list(claim.tables),
                "expect": _encode(claim.expect),
                "readings": readings,
            }
        )
    body = {
        "schema": SCHEMA,
        "arithmetic": SEMANTICS,
        "contract": contract_content_sha256(contract),
        "tables": _encode(rules.tables),
        "dates": _encode(rules.dates),
        "claims": claims,
    }
    return {**body, "digest": digest_of(body)}


def check_frame(plan: Mapping[str, Any], counts: Mapping[str, int]) -> None:
    """Check exact per-claim pair counts from a complete independently agreed frame."""
    if counts.keys() != {claim["id"] for claim in plan["claims"]}:
        raise _refuse("frame_mismatch", "Every claim must have a frame count.")
    for claim in plan["claims"]:
        count = counts[claim["id"]]
        if type(count) is not int or count < 0:
            raise _refuse("frame_mismatch", "Frame counts must be nonnegative integers.")
        if claim["route"] == "slow" and count > claim["max_pairs"]:
            raise _refuse("slow_limit_exceeded", "The frame exceeds its frozen solver limit.")
