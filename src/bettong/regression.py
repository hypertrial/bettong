"""Golden-witness regression, negative-control harness and qualification gate."""

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong.canonical import file_sha256
from bettong.errors import BettongError, PreconditionError, ValidationError
from bettong.evidence import ClaimResult
from bettong.policy import GateResult
from bettong.solver import Verdict

_MISSING = "MISSING"  # a claim the golden evaluation did not report; it never passes, whatever was expected


@dataclass(frozen=True)
class RegressionCase:
    """One golden claim: the outcome the contract expects and the outcome the checker gave."""

    claim_id: str
    expected: str
    actual: str

    @property
    def passed(self) -> bool:
        """Return True when the claim was reported and its outcome equals the expected one."""
        return self.expected == self.actual != _MISSING


@dataclass(frozen=True)
class NegativeControl:
    """A deliberately wrong input and the verdict a correct checker must return for it.

    observations and reported have the shapes the checker receives for one unit: its records, and its whole
    reported observation, not only the values.
    """

    name: str
    observations: list[dict[str, Any]]
    reported: dict[str, Any]
    expected: Verdict


def check_golden(
    contract: Mapping[str, Any], golden_path: Path, evaluate: Callable[[Path], Mapping[str, str]]
) -> list[RegressionCase]:
    """Return one case per claim in regression.expected, after checking the golden file is unchanged.

    The file's SHA-256 must equal regression.golden_sha256 before evaluate is called. evaluate maps claim ids
    to actual outcomes. A claim the evaluation did not report gives a failed case (actual "MISSING"). Cases
    are sorted by claim id. Raises PreconditionError: file_missing or file_unreadable (from the file read),
    golden_drift (hash mismatch). Raises ValidationError: unexpected_claim (the evaluation reports a claim
    that regression.expected does not list). No side effects beyond reading the file.
    """
    regression = contract["regression"]
    if file_sha256(golden_path) != regression["golden_sha256"]:
        raise PreconditionError(
            f"golden witness {golden_path} does not match regression.golden_sha256",
            code="golden_drift",
            next_action="Restore the golden file, or make a new contract version with its new hash.",
        )
    expected = regression["expected"]
    actual = evaluate(golden_path)
    extra = sorted(set(actual) - set(expected))
    if extra:
        raise ValidationError(
            f"golden evaluation reports claims the contract does not expect: {', '.join(extra)}",
            code="unexpected_claim",
            next_action="Remove those claims from the evaluation, or list them in regression.expected.",
        )
    return [
        RegressionCase(claim_id, expected[claim_id], actual.get(claim_id, _MISSING))
        for claim_id in sorted(expected)
    ]


def run_negative_controls(
    checker: Callable[[list[dict[str, Any]], dict[str, Any], Mapping[str, Any]], ClaimResult],
    controls: Sequence[NegativeControl],
    contract: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Run checker on each control and return {"name", "expected", "actual", "passed"} for each.

    The checker receives deep copies, so it cannot alter the controls or the contract. A control passes only
    when the checker's verdict equals its expected verdict. A checker that raises a
    non-Bettong exception fails its control with actual "ERROR"; a BettongError propagates. Raises
    PreconditionError (no_negative_controls) when no control expects UNSAT, since then the harness cannot show
    that it catches a contradiction. No side effects.
    """
    if not any(control.expected == Verdict.UNSAT for control in controls):
        raise PreconditionError(
            "no negative control expects UNSAT, so the harness cannot show it catches errors",
            code="no_negative_controls",
            next_action="Add a control with a contradictory input whose expected verdict is UNSAT.",
        )
    results = []
    for control in controls:
        try:
            actual = str(
                checker(deepcopy(control.observations), deepcopy(control.reported), deepcopy(contract))[
                    "verdict"
                ]
            )
            passed = actual == control.expected
        except BettongError:
            raise
        except Exception:
            actual, passed = "ERROR", False
        results.append(
            {"name": control.name, "expected": str(control.expected), "actual": actual, "passed": passed}
        )
    return results


def qualify(*, golden: Sequence[RegressionCase], controls: Sequence[Mapping[str, Any]]) -> GateResult:
    """Return the regression gate: every golden case must pass and every control must pass.

    Failures are collected, never raised. Codes: golden_regression (a failed golden case, or no golden
    cases at all) and negative_control_failed (a failed control, no control that expects UNSAT, or no golden
    case or control that expects a SAT, which a checker answering only UNSAT would otherwise pass). Each
    failure is {"code", "next_action"}. No side effects.
    """
    failures: list[dict[str, str]] = []
    if not golden:
        failures.append(
            {
                "code": "golden_regression",
                "next_action": "Add the golden claims to regression.expected in a new contract version.",
            }
        )
    for case in golden:
        if not case.passed:
            failures.append(
                {
                    "code": "golden_regression",
                    "next_action": f"Restore golden claim {case.claim_id!r} to {case.expected!r}, "
                    "or make a new contract version.",
                }
            )
    # An outcome is the verdicts of a claim's units, joined by commas.
    if not any(Verdict.SAT in case.expected.split(",") for case in golden) and not any(
        control["expected"] == Verdict.SAT for control in controls
    ):
        failures.append(
            {
                "code": "negative_control_failed",
                "next_action": "Add a control with a consistent input whose expected verdict is SAT.",
            }
        )
    if not any(control["expected"] == Verdict.UNSAT for control in controls):
        failures.append(
            {
                "code": "negative_control_failed",
                "next_action": "Add a negative control whose expected verdict is UNSAT.",
            }
        )
    for control in controls:
        if not control["passed"] or control["actual"] != control["expected"]:
            failures.append(
                {
                    "code": "negative_control_failed",
                    "next_action": f"Fix the checker: control {control['name']!r} gave {control['actual']!r}, "
                    f"expected {control['expected']!r}.",
                }
            )
    return GateResult(passed=not failures, failures=tuple(failures))
