"""Audit reports: verdict tallies over sealed evidence, coverage gates and headline reproduction (SPEC 7.4, 10)."""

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


def tally(rows: Sequence[Mapping[str, Any]], expected_refs: Collection[str]) -> dict[str, int]:
    """Return all eight counts for rows checked against the frame expected_refs.

    Each row counts once under COUNT_FOR. missing is the expected units with no row, so expected equals
    compatible + contradictory + inconclusive + unavailable + missing + blocked by construction.
    processed is the number of rows. Raises ValidationError: duplicate_unit (a unit repeated among rows, or
    among expected_refs), out_of_frame (a row for a unit that is not expected) and invalid_verdict. No side
    effects.
    """
    frame = _frame(expected_refs)
    counts = dict.fromkeys(COUNT_NAMES, 0)
    seen: set[str] = set()
    # Messages give row positions: they can reach the ledger, and unit refs come from source data.
    for index, row in enumerate(rows):
        unit, verdict = row["unit_ref"], row.get("verdict")
        if unit in seen:
            raise ValidationError(
                f"rows[{index}] repeats the unit of an earlier row",
                code="duplicate_unit",
                next_action="Keep exactly one evidence record per unit.",
            )
        if unit not in frame:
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
        seen.add(unit)
        counts[category] += 1
    counts["expected"] = len(frame)
    counts["processed"] = len(seen)
    counts["missing"] = len(frame) - len(seen)
    return counts


def build_audit(
    *,
    contract: Mapping[str, Any],
    frame: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    expected_refs: Collection[str],
    inputs: Mapping[str, str],
    actor: Actor,
) -> dict[str, Any]:
    """Return an audit report built from one sealed evidence record per unit.

    frame gives kind and window; expected_units is set to the number of expected_refs. Each record must pass
    check_evidence and its contract hash must be this contract's. Rows are sorted by unit_ref. The result is
    validated against the audit-report schema. Raises ValidationError: the codes of check_evidence,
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
                "unit_ref": record["subject"]["ref"],
                "source_sha256": record["source"]["sha256"],
                "verdict": record["verdict"],
                "evidence_digest": record["digest"],
            }
        )
    rows.sort(key=lambda row: row["unit_ref"])
    counts = tally(rows, expected_refs)
    audit = {
        "schema": "bettong.audit-report/1",
        "investigation": contract["investigation"],
        "contract_content_sha256": contract_hash,
        "frame": {**frame, "expected_units": counts["expected"]},
        "counts": counts,
        "rows": rows,
        "inputs": dict(inputs),
        "generated_by": {"actor": actor.agent_id, "bettong_version": bettong.__version__},
    }
    validate_instance("audit-report", audit)
    return audit


def check_coverage(
    audit: Mapping[str, Any], contract: Mapping[str, Any], expected_refs: Collection[str]
) -> None:
    """Hard-fail an audit that does not cover its frame, or whose coverage is below the contract minimum.

    Counts are recomputed from the rows with tally and all eight stored counts must equal them. Checks, in
    order: duplicate_unit, out_of_frame, invalid_verdict (from tally), missing_digest (a row without a
    64-hex evidence_digest), duplicate_evidence (one digest on several rows), count_mismatch (stored counts,
    or frame.expected_units), contract_mismatch (contract_content_sha256, or investigation) and
    coverage_below_minimum (against promotion.min_coverage). Raises ValidationError with the first code that
    fails. The audit should already pass validate_instance. No side effects.
    """
    for problem in _coverage_problems(audit, contract, tally(audit["rows"], expected_refs)):
        raise problem


def audit_failures(audit: Mapping[str, Any], contract: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return every gate that the audit fails under contract, as {"code", "next_action"}; empty when it passes.

    Params: an audit that passes validate_instance and a contract that passes validate_contract. Without the
    real unit list, the frame is taken to be the units with a row plus as many missing ones as
    frame.expected_units leaves over. Everything is counted from the rows, never read from the stored counts.

    Codes: those of check_coverage; missing_units (also an audit without rows); blocked_units;
    inconclusive_overrun (against promotion.max_inconclusive); contract_mismatch, also for a frame kind that is
    not FRAME_KIND of the contract's mode. An audit that repeats a unit cannot be counted and gives only
    duplicate_unit. Contradictory units never fail a gate. No failed gate is raised. No side effects.
    """
    rows, expected = audit["rows"], audit["frame"]["expected_units"]
    try:
        counts = tally(rows, {row["unit_ref"] for row in rows})
    except ValidationError as error:
        return [failure_from(error)]
    # A frame smaller than its rows leaves a negative number, which no stored count can equal.
    counts |= {"expected": expected, "missing": expected - len(rows)}
    failures = [failure_from(problem) for problem in _coverage_problems(audit, contract, counts)]
    kind, limit = FRAME_KIND[contract["mode"]], contract["promotion"]["max_inconclusive"]
    if audit["frame"]["kind"] != kind:
        failures.append(
            {"code": "contract_mismatch", "next_action": f"Rebuild the audit with frame kind {kind!r}."}
        )
    if counts["missing"] > 0 or not rows:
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


def check_headline(counts: Mapping[str, int], independent: Mapping[str, int]) -> None:
    """Check that an independent recount reproduces the headline counts exactly.

    independent must give expected, compatible and contradictory. Any other key must be a count name. Every
    value must be an int (bool and float are refused) equal to the audit's count. Raises ValidationError
    (replication_mismatch) on any difference, missing key or unknown key. No side effects.
    """
    differing = {name for name in _HEADLINE if name not in independent}
    differing |= {
        name
        for name in COUNT_NAMES
        if name in independent
        and (type(independent[name]) is not int or counts.get(name) != independent[name])
    }
    problems = sorted(differing)
    if unknown := len(independent.keys() - set(COUNT_NAMES)):  # not named: they are the lab's text
        problems.append(f"{unknown} unknown names")
    if problems:
        raise ValidationError(
            f"independent recount differs from the audit on: {', '.join(problems)}",
            code="replication_mismatch",
            next_action="Find out why the independent recount disagrees. Do not edit either side to match.",
        )


def _frame(expected_refs: Collection[str]) -> frozenset[str]:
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
    audit: Mapping[str, Any], contract: Mapping[str, Any], counts: Mapping[str, int]
) -> Iterator[ValidationError]:
    """Yield what check_coverage raises after its tally, in its order. counts are recomputed, not stored."""
    if not all(_SHA256.fullmatch(str(row.get("evidence_digest"))) for row in audit["rows"]):
        yield ValidationError(
            "a row has no evidence digest",
            code="missing_digest",
            next_action="Give every row the sha256 digest of its sealed evidence record.",
        )
    digests = [row.get("evidence_digest") for row in audit["rows"]]
    if len(set(digests)) != len(digests):
        yield ValidationError(
            "one evidence digest serves several units",
            code="duplicate_evidence",
            next_action="Give each unit its own sealed evidence record.",
        )
    stored = audit["counts"]
    differing = sorted(name for name in COUNT_NAMES if stored.get(name) != counts[name])
    if differing or audit["frame"]["expected_units"] != counts["expected"]:
        yield ValidationError(
            f"stored counts do not match the rows: {', '.join(differing) or 'frame.expected_units'}",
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
    if _coverage(counts) < parse_rational(minimum):
        yield ValidationError(
            f"{counts['compatible'] + counts['contradictory']} decided units are too few for the minimum "
            f"coverage {minimum}",
            code="coverage_below_minimum",
            next_action="Process the missing units, or record why they cannot be decided.",
        )
