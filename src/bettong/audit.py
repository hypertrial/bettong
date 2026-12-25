"""Audit reports: verdict tallies over sealed evidence, coverage gates and headline reproduction."""

import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from fractions import Fraction
from typing import Any

import bettong
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, ValidationError
from bettong.evidence import check_evidence
from bettong.exact import parse_rational
from bettong.ledger import Actor
from bettong.schemas import validate_instance

COUNT_FOR: dict[str, str] = {
    "SAT": "compatible",
    "UNSAT": "contradictory",
    "UNKNOWN": "inconclusive",
    "TIMEOUT": "inconclusive",
    "UNAVAILABLE": "unavailable",
    "ERROR": "blocked",
}
FRAME_KIND: dict[str, str] = {  # the audit frame kind that belongs to each contract mode
    "exploratory": "discovery",
    "frozen": "confirmation",
    "prospective": "prospective",
}
COUNT_NAMES = (
    "expected",
    "processed",
    "compatible",
    "contradictory",
    "inconclusive",
    "unavailable",
    "missing",
    "blocked",
)
_HEADLINE = ("expected", "compatible", "contradictory")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def tally(rows: Sequence[Mapping[str, Any]], expected_refs: Collection[tuple[str, str]]) -> dict[str, int]:
    """Return all eight counts for rows checked against the frame expected_refs, of (claim_id, unit_ref) pairs.

    Each row counts once under COUNT_FOR. missing is the expected pairs with no row, so expected equals
    compatible + contradictory + inconclusive + unavailable + missing + blocked by construction.
    processed is the number of rows. Raises ValidationError: duplicate_unit (a pair repeated among rows, or
    among expected_refs), out_of_frame (a row for a pair that is not expected) and invalid_verdict. No side
    effects.
    """
    frame = _frame(expected_refs)
    counts = dict.fromkeys(COUNT_NAMES, 0)
    seen: set[tuple[str, str]] = set()
    # Messages give row positions: they can reach the ledger, and unit refs come from source data.
    for index, row in enumerate(rows):
        pair, verdict = (row["claim_id"], row["unit_ref"]), row.get("verdict")
        if pair in seen:
            raise ValidationError(
                f"rows[{index}] repeats the claim and unit of an earlier row",
                code="duplicate_unit",
                next_action="Keep exactly one evidence record per claim and unit.",
            )
        if pair not in frame:
            raise ValidationError(
                f"rows[{index}] is for a unit outside the expected frame",
                code="out_of_frame",
                next_action="Remove the row, or correct the expected units if the frame is wrong.",
            )
        category = COUNT_FOR.get(verdict) if isinstance(verdict, str) else None
        if category is None:
            raise ValidationError(
                f"rows[{index}] has an unknown verdict",
                code="invalid_verdict",
                next_action=f"Use one of: {', '.join(COUNT_FOR)}.",
            )
        seen.add(pair)
        counts[category] += 1
    counts["expected"] = len(frame)
    counts["processed"] = len(seen)
    counts["missing"] = len(frame) - len(seen)
    return counts


def claim_tallies(
    contract: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    expected_refs: Collection[tuple[str, str]],
) -> dict[str, dict[str, int]]:
    """Return the counts of tally for each claim of contract alone, in the contract's order.

    Raises the errors of tally, and ValidationError (out_of_frame) for an expected pair, and so for a row,
    whose claim the contract does not have: it would be counted for no claim. No side effects.
    """
    tally(rows, expected_refs)
    claim_ids = [claim["id"] for claim in contract["claims"]]
    if not set(claim_ids) >= {claim_id for claim_id, _ in expected_refs}:
        raise ValidationError(
            "an expected pair names a claim that the contract does not have",
            code="out_of_frame",
            next_action="Expect only claims of the contract.",
        )
    return {
        claim_id: tally(
            [row for row in rows if row["claim_id"] == claim_id],
            [pair for pair in expected_refs if pair[0] == claim_id],
        )
        for claim_id in claim_ids
    }


def build_audit(
    *,
    contract: Mapping[str, Any],
    frame: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    expected_refs: Collection[tuple[str, str]],
    inputs: Mapping[str, str],
    actor: Actor,
) -> dict[str, Any]:
    """Return an audit report built from one sealed evidence record per (claim_id, unit_ref) pair.

    frame gives kind and window; expected is set to the number of expected_refs of each claim. Each record
    must pass check_evidence and its contract hash must be this contract's. Rows are sorted by
    (claim_id, unit_ref). counts is the total over all pairs, and claims holds the counts of each claim. The
    result is validated against the audit-report schema. Raises ValidationError: the codes of check_evidence,
    contract_mismatch, duplicate_unit, out_of_frame, invalid_verdict and schema_invalid. No side effects.
    """
    contract_hash = contract_content_sha256(contract)
    rows = []
    for index, record in enumerate(evidence):
        check_evidence(record)
        if record["contract"]["content_sha256"] != contract_hash:
            raise ValidationError(
                f"evidence[{index}] was made under another contract",
                code="contract_mismatch",
                next_action="Re-run the unit under the current contract version.",
            )
        rows.append(
            {
                "claim_id": record["subject"]["grain"]["claim_id"],
                "unit_ref": record["subject"]["ref"],
                "source_sha256": record["source"]["sha256"],
                "verdict": record["verdict"],
                "evidence_digest": record["digest"],
            }
        )
    rows.sort(key=lambda row: (row["claim_id"], row["unit_ref"]))
    claims = claim_tallies(contract, rows, expected_refs)
    audit = {
        "schema": "bettong.audit-report/2",
        "investigation": contract["investigation"],
        "contract_content_sha256": contract_hash,
        "frame": {**frame, "expected": {claim_id: counts["expected"] for claim_id, counts in claims.items()}},
        "counts": _total(claims),
        "claims": claims,
        "rows": rows,
        "inputs": dict(inputs),
        "generated_by": {"actor": actor.agent_id, "bettong_version": bettong.__version__},
    }
    validate_instance("audit-report", audit)
    return audit


def check_coverage(
    audit: Mapping[str, Any], contract: Mapping[str, Any], expected_refs: Collection[tuple[str, str]]
) -> None:
    """Hard-fail an audit that does not cover its frame, or has a claim covered below the contract minimum.

    Counts are recomputed from the rows with claim_tallies, and all stored counts must equal them. Checks, in
    order: duplicate_unit, out_of_frame, invalid_verdict (from claim_tallies), missing_digest (a row without a
    64-hex evidence_digest), duplicate_evidence (one digest on several rows), count_mismatch (counts, claims
    or frame.expected), contract_mismatch (contract_content_sha256, or investigation) and
    claim_coverage_below_minimum (a claim without a decided unit, or below promotion.min_coverage on its own).
    Raises ValidationError with the first code that fails. The audit should already pass validate_instance.
    No side effects.
    """
    claims = claim_tallies(contract, audit["rows"], expected_refs)
    for problem in _coverage_problems(audit, contract, claims):
        raise problem


def audit_failures(audit: Mapping[str, Any], contract: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return every gate that the audit fails under contract, as {"code", "next_action"}; empty when it passes.

    Params: an audit that passes validate_instance and a contract that passes validate_contract. Without the
    real unit list, the frame of each claim is taken to be the units with a row plus as many missing ones as
    frame.expected leaves over. Everything is counted from the rows, never read from the stored counts.

    Codes: those of check_coverage; missing_units (also an audit without rows); blocked_units;
    inconclusive_overrun (against promotion.max_inconclusive); contract_mismatch, also for a frame kind that is
    not FRAME_KIND of the contract's mode. An audit that repeats a pair, or has a row for an unknown claim,
    cannot be counted and gives only duplicate_unit or out_of_frame. Contradictory units never fail a gate.
    No failed gate is raised. No side effects.
    """
    rows, expected = audit["rows"], audit["frame"]["expected"]
    try:
        claims = claim_tallies(contract, rows, {(row["claim_id"], row["unit_ref"]) for row in rows})
    except ValidationError as error:
        return [failure_from(error)]
    for claim_id, found in claims.items():
        # A frame smaller than its rows leaves a negative number, which no stored count can equal.
        number = expected.get(claim_id, 0)
        found |= {"expected": number, "missing": number - found["processed"]}
    counts = _total(claims)
    failures = [failure_from(problem) for problem in _coverage_problems(audit, contract, claims)]
    kind, limit = FRAME_KIND[contract["mode"]], contract["promotion"]["max_inconclusive"]
    if audit["frame"]["kind"] != kind:
        failures.append(
            {"code": "contract_mismatch", "next_action": f"Rebuild the audit with frame kind {kind!r}."}
        )
    if any(found["missing"] > 0 for found in claims.values()) or not rows:
        failures.append(
            {
                "code": "missing_units",
                "next_action": f"Audit every expected unit. Only {len(rows)} have a row.",
            }
        )
    if counts["blocked"]:
        failures.append(
            {
                "code": "blocked_units",
                "next_action": f"Fix the errors of {counts['blocked']} units and check them again.",
            }
        )
    if counts["inconclusive"] > limit:
        failures.append(
            {
                "code": "inconclusive_overrun",
                "next_action": f"Decide more units: {counts['inconclusive']} are inconclusive, "
                f"above the maximum of {limit}.",
            }
        )
    return failures


def failure_from(error: BettongError) -> dict[str, str]:
    """Return error as a gate failure. It has no message field, so next_action carries the message too."""
    return {"code": error.code, "next_action": f"{error.next_action} ({error.message})"}


def check_headline(
    claims: Mapping[str, Mapping[str, int]], independent: Mapping[str, Mapping[str, int]]
) -> None:
    """Check that an independent recount reproduces the headline counts of every claim exactly.

    claims are the audit's counts by claim id. independent must give the same claim ids, and for each one
    expected, compatible and contradictory. Any other key must be a count name. Every value must be an int
    (bool and float are refused) equal to the claim's count. Raises ValidationError (replication_mismatch),
    naming the claims and counts that differ, on any difference, missing key or unknown key. No side effects.
    """
    problems: list[str] = []
    unknown = 0
    for claim_id, counts in claims.items():
        given = independent.get(claim_id)
        if not isinstance(given, Mapping):
            problems.append(claim_id)
            continue
        differing = {name for name in _HEADLINE if name not in given}
        differing |= {
            name
            for name in COUNT_NAMES
            if name in given and (type(given[name]) is not int or counts.get(name) != given[name])
        }
        problems += [f"{claim_id}.{name}" for name in sorted(differing)]
        unknown += len(given.keys() - set(COUNT_NAMES))
    if extra := len(independent.keys() - claims.keys()):  # not named: they are the lab's text
        problems.append(f"{extra} unknown claims")
    if unknown:
        problems.append(f"{unknown} unknown names")
    if problems:
        raise ValidationError(
            f"independent recount differs from the audit on: {', '.join(problems)}",
            code="replication_mismatch",
            next_action="Find out why the independent recount disagrees. Do not edit either side to match.",
        )


def _total(claims: Mapping[str, Mapping[str, int]]) -> dict[str, int]:
    return {name: sum(counts[name] for counts in claims.values()) for name in COUNT_NAMES}


def _frame(expected_refs: Collection[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    frame = frozenset(expected_refs)
    if len(frame) != len(expected_refs):
        raise ValidationError(
            "expected units repeat",
            code="duplicate_unit",
            next_action="List each expected unit exactly once.",
        )
    return frame


def _coverage(counts: Mapping[str, int]) -> Fraction:
    if counts["expected"] == 0:
        return Fraction(0)
    return Fraction(counts["compatible"] + counts["contradictory"], counts["expected"])


def _coverage_problems(
    audit: Mapping[str, Any], contract: Mapping[str, Any], claims: Mapping[str, Mapping[str, int]]
) -> Iterator[ValidationError]:
    """Yield what check_coverage raises after its tallies, in its order. claims are recomputed, not stored."""
    if not all(_SHA256.fullmatch(str(row.get("evidence_digest"))) for row in audit["rows"]):
        yield ValidationError(
            "a row has no evidence digest",
            code="missing_digest",
            next_action="Give every row the sha256 digest of its sealed evidence record.",
        )
    digests = [row.get("evidence_digest") for row in audit["rows"]]
    if len(set(digests)) != len(digests):
        yield ValidationError(
            "one evidence digest serves several rows",
            code="duplicate_evidence",
            next_action="Give each claim and unit its own sealed evidence record.",
        )
    totals, stored, stated = _total(claims), audit["counts"], audit.get("claims", {})
    differing = sorted(name for name in COUNT_NAMES if stored.get(name) != totals[name])
    differing += [f"claims.{claim_id}" for claim_id in claims if stated.get(claim_id) != claims[claim_id]]
    if stated.keys() - claims.keys():
        differing.append("claims the contract does not have")
    if audit["frame"]["expected"] != {claim_id: counts["expected"] for claim_id, counts in claims.items()}:
        differing.append("frame.expected")
    if differing:
        yield ValidationError(
            f"stored counts do not match the rows: {', '.join(differing)}",
            code="count_mismatch",
            next_action="Rebuild the audit from its evidence records.",
        )
    if (audit["contract_content_sha256"], audit["investigation"]) != (
        contract_content_sha256(contract),
        contract["investigation"],
    ):
        yield ValidationError(
            "the audit was made under another contract",
            code="contract_mismatch",
            next_action="Rebuild the audit under the current contract version.",
        )
    minimum = contract["promotion"]["min_coverage"]
    short = [
        claim_id
        for claim_id, counts in claims.items()
        if not counts["compatible"] + counts["contradictory"] or _coverage(counts) < parse_rational(minimum)
    ]
    if short or not claims:
        yield ValidationError(
            f"claims without a decided unit, or below the minimum coverage {minimum}: {', '.join(short)}",
            code="claim_coverage_below_minimum",
            next_action="Give each named claim at least one unit and process its missing units, or remove it "
            "in a new contract version.",
        )
