"""Audit reports: verdict tallies recounted from evidence packs, coverage gates and headline reproduction."""

from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from fractions import Fraction
from itertools import pairwise
from typing import Any

from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, ValidationError
from bettong.evidence import checked_packs
from bettong.exact import parse_rational
from bettong.schemas import validate_instance

Checked = Iterable[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]]  # what checked_packs yields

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


def recount(
    contract: Mapping[str, Any], packs: Checked, expected: Mapping[str, int]
) -> dict[str, dict[str, Any]]:
    """Return the eight counts of each claim of contract, in the contract's order, counted from the packs.

    packs are those of checked_packs, and expected the number of pairs each claim has to cover. Each record counts
    once under COUNT_FOR. missing is expected less the records, negative when there are more records than that.
    Each claim also has "check", the contract's "linear" or "lab": whose word its verdicts are.
    Raises ValidationError (out_of_frame: a pack of a claim that the contract does not have) and the errors of
    checked_packs. No side effects.
    """
    claims: dict[str, dict[str, Any]] = {
        claim["id"]: {**dict.fromkeys(COUNT_NAMES, 0), "check": claim["check"]}
        for claim in contract["claims"]
    }
    for entry, records in packs:
        counts = claims.get(entry["claim_id"])
        if counts is None:
            raise _out_of_frame("a record is for a claim that the contract does not have")
        for record in records:
            counts[COUNT_FOR[record["verdict"]]] += 1
            counts["processed"] += 1
    for claim_id, counts in claims.items():
        counts["expected"] = expected.get(claim_id, 0)
        counts["missing"] = counts["expected"] - counts["processed"]
    return claims


def recount_frame(
    contract: Mapping[str, Any], packs: Checked, expected_refs: Collection[tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    """Return what recount returns, against the frame expected_refs, of (claim_id, unit_ref) pairs.

    missing is the expected pairs with no record, so expected equals compatible + contradictory + inconclusive +
    unavailable + missing + blocked by construction. Raises ValidationError: duplicate_unit (a pair repeated in
    expected_refs), out_of_frame (a record, or an expected pair, that the frame or the contract does not have),
    and the errors of checked_packs. No side effects.
    """
    frame = sorted(expected_refs)
    if any(first == second for first, second in pairwise(frame)):
        raise ValidationError(
            "expected units repeat",
            code="duplicate_unit",
            next_action="List each expected unit exactly once.",
        )
    expected = Counter(claim_id for claim_id, _ in frame)
    if not expected.keys() <= {claim["id"] for claim in contract["claims"]}:
        raise _out_of_frame("an expected pair names a claim that the contract does not have")
    return recount(contract, _within(packs, frame), expected)


def _within(packs: Checked, frame: Sequence[tuple[str, str]]) -> Checked:
    """Pass the packs on, after checking that each record is for a pair of the sorted frame."""
    pairs = iter(frame)  # walked once: the records are strictly increasing
    for entry, records in packs:
        for record in records:
            pair = (entry["claim_id"], record["subject"]["ref"])
            if next((found for found in pairs if found >= pair), None) != pair:
                raise _out_of_frame("a record is for a unit outside the expected frame")
        yield entry, records


def build_audit(
    *,
    contract: Mapping[str, Any],
    frame: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
    inputs: Mapping[str, str],
    made_by: Mapping[str, Any],
) -> dict[str, Any]:
    """Return an audit report built from packs of sealed evidence records.

    evidence gives the packs in the order of their index, read once; checked_packs says what each must be. made_by
    says who made them: package, version, git_revision and actor. frame gives kind and window; expected is set to
    the number of expected_refs of each claim. counts is the total over all pairs, claims the counts of each
    claim, and packs the index entry of each pack. The result is validated against the audit-report schema.
    Raises ValidationError: the errors of recount_frame and schema_invalid. No side effects.
    """
    entries: list[Mapping[str, Any]] = []

    def listed() -> Checked:
        for entry, records in checked_packs(evidence, contract=contract, need="counts"):
            entries.append(entry)
            yield entry, records

    claims = recount_frame(contract, listed(), expected_refs)
    audit = {
        "schema": "bettong.audit-report/4",
        "investigation": contract["investigation"],
        "contract_content_sha256": contract_content_sha256(contract),
        "frame": {**frame, "expected": {claim_id: counts["expected"] for claim_id, counts in claims.items()}},
        "counts": _total(claims),
        "claims": claims,
        "packs": entries,
        "made_by": dict(made_by),
        "inputs": dict(inputs),
    }
    validate_instance("audit-report", audit)
    return audit


def check_coverage(
    audit: Mapping[str, Any],
    contract: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
) -> None:
    """Hard-fail an audit that does not cover its frame, or has a claim covered below the contract minimum.

    Counts are recomputed from the packs of evidence, which must be those that audit.packs lists, with
    recount_frame, and all stored counts must equal them. Checks, in order: the errors of recount_frame,
    count_mismatch (counts, claims or frame.expected), contract_mismatch (contract_content_sha256, or
    investigation) and claim_coverage_below_minimum (a claim without a decided unit, or below
    promotion.min_coverage on its own). Raises ValidationError with the first code that fails. The audit should
    already pass validate_instance. No side effects.
    """
    packs = checked_packs(evidence, contract=contract, listed=audit["packs"], need="counts")
    claims = recount_frame(contract, packs, expected_refs)
    for problem in _coverage_problems(audit, contract, claims):
        raise problem


def audit_failures(
    audit: Mapping[str, Any], contract: Mapping[str, Any], evidence: Iterable[Sequence[Mapping[str, Any]]]
) -> list[dict[str, str]]:
    """Return every gate that the audit fails under contract, as {"code", "next_action"}; empty when it passes.

    Params: an audit that passes validate_instance, a contract that passes validate_contract, and the packs that
    audit.packs lists. Everything is counted from the packs, never read from the stored counts. Without the real
    unit list, frame.expected says how many pairs each claim has to cover.

    Evidence that cannot be counted gives only one failure, with the code of recount or checked_packs. Otherwise
    the failures are those of gate_failures. No failed gate is raised, and what stops the reading of the packs
    without judging them (object_corrupt, and any error that is no ValidationError) passes through. No side effects.
    """
    try:
        packs = checked_packs(evidence, contract=contract, listed=audit["packs"], need="counts")
        claims = recount(contract, packs, audit["frame"]["expected"])
    except ValidationError as error:
        if error.code == "object_corrupt":  # a damaged store is no finding about the evidence
            raise
        return [failure_from(error)]
    return gate_failures(audit, contract, claims)


def gate_failures(
    audit: Mapping[str, Any], contract: Mapping[str, Any], claims: Mapping[str, Mapping[str, int]]
) -> list[dict[str, str]]:
    """Return what audit_failures returns, given claims as recount counted them from the audit's packs.

    Codes: those of check_coverage after its recount; missing_units (also an audit without records);
    blocked_units; inconclusive_overrun (against promotion.max_inconclusive); contract_mismatch, also for a frame
    kind that is not FRAME_KIND of the contract's mode. Contradictory units never fail a gate. No side effects.
    """
    counts = _total(claims)
    failures = [failure_from(problem) for problem in _coverage_problems(audit, contract, claims)]
    kind, limit = FRAME_KIND[contract["mode"]], contract["promotion"]["max_inconclusive"]
    if audit["frame"]["kind"] != kind:
        failures.append(
            {"code": "contract_mismatch", "next_action": f"Rebuild the audit with frame kind {kind!r}."}
        )
    if any(found["missing"] > 0 for found in claims.values()) or not counts["processed"]:
        failures.append(
            {
                "code": "missing_units",
                "next_action": f"Audit every expected unit. Only {counts['processed']} have a record.",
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


def _out_of_frame(problem: str) -> ValidationError:
    return ValidationError(
        problem,
        code="out_of_frame",
        next_action="Expect only claims of the contract, and keep records of expected units only.",
    )


def _coverage(counts: Mapping[str, int]) -> Fraction:
    if counts["expected"] == 0:
        return Fraction(0)
    return Fraction(counts["compatible"] + counts["contradictory"], counts["expected"])


def _coverage_problems(
    audit: Mapping[str, Any], contract: Mapping[str, Any], claims: Mapping[str, Mapping[str, int]]
) -> Iterator[ValidationError]:
    """Yield what check_coverage raises after its recount, in its order. claims are recomputed, not stored."""
    totals, stored, stated = _total(claims), audit["counts"], audit.get("claims", {})
    differing = sorted(name for name in COUNT_NAMES if stored.get(name) != totals[name])
    differing += [f"claims.{claim_id}" for claim_id in claims if stated.get(claim_id) != claims[claim_id]]
    if stated.keys() - claims.keys():
        differing.append("claims the contract does not have")
    if audit["frame"]["expected"] != {claim_id: counts["expected"] for claim_id, counts in claims.items()}:
        differing.append("frame.expected")
    if differing:
        yield ValidationError(
            f"stored counts do not match the packs: {', '.join(differing)}",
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
