"""Golden-witness regression, negative-control harness and qualification gate."""

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bettong.canonical import file_sha256
from bettong.documents import compile_contract
from bettong.errors import BettongError, PreconditionError, ValidationError
from bettong.evidence import (
    NO_DATE,
    ClaimResult,
    after_rules,
    check_claim,
    checker_missing,
    dated_rules,
    declared_verdict,
    left_out,
)
from bettong.policy import GateResult
from bettong.rules import decide, read_unit, solver_work
from bettong.solver import Verdict

_MISSING = "MISSING"  # a pair the golden evaluation did not report; it never passes, whatever was expected


@dataclass(frozen=True)
class RegressionCase:
    """One golden unit of a claim: the verdict the contract expects and the verdict the checker gave."""

    claim_id: str
    unit_ref: str
    expected: str
    actual: str

    @property
    def passed(self) -> bool:
        """Return True when the unit was reported and its verdict equals the expected one."""
        return self.expected == self.actual != _MISSING


@dataclass(frozen=True)
class NegativeControl:
    """A deliberately wrong input and the verdict a correct checker must return for it.

    rows are one unit's rows in the reader's shape without unit_ref and table: {table: [{"ref", "values"}]},
    every value the text of the source. They are read like real data before the checker gets them.
    """

    name: str
    claim_id: str
    unit_ref: str
    rows: dict[str, list[dict[str, Any]]]
    expected: Verdict


def check_golden(
    contract: Mapping[str, Any],
    golden_path: Path,
    evaluate: Callable[[Path], Mapping[str, Mapping[str, str]]],
) -> list[RegressionCase]:
    """Return one case per unit of each claim in regression.expected, after checking the golden file is
    unchanged.

    The file's SHA-256 must equal regression.golden_sha256 before evaluate is called. evaluate maps claim ids
    to {unit_ref: actual verdict}. A listed unit the evaluation did not report gives a failed case (actual
    "MISSING"). Cases are sorted by (claim_id, unit_ref). Raises PreconditionError: file_missing or
    file_unreadable (from the file read), golden_drift (hash mismatch). Raises ValidationError: unexpected_unit
    (the evaluation reports a unit that regression.expected does not list for its claim). No side effects
    beyond reading the file.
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
    extra = sum(len(units.keys() - expected.get(claim_id, {}).keys()) for claim_id, units in actual.items())
    if extra:  # counted, not named: they come from the golden file
        raise ValidationError(
            f"golden evaluation reports {extra} units the contract does not expect",
            code="unexpected_unit",
            next_action="Remove those units from the evaluation, or list them in regression.expected.",
        )
    return [
        RegressionCase(claim_id, unit_ref, verdict, actual.get(claim_id, {}).get(unit_ref, _MISSING))
        for claim_id, units in sorted(expected.items())
        for unit_ref, verdict in sorted(units.items())
    ]


def run_negative_controls(
    checker: Callable[[str, str, dict[str, list[dict[str, Any]]], Mapping[str, Any]], ClaimResult] | None,
    controls: Sequence[NegativeControl],
    contract: Mapping[str, Any],
    *,
    spent: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Run checker on each control and return {"name", "claim_id", "expected", "actual", "passed"} for each.

    checker has the parameters of CheckerAdapter.check, and may be None when no control is of a "lab" claim. A
    control of a "linear" claim runs no lab code: rules.decide decides its rows, and "actual" is
    evidence.declared_verdict, as for real data. The checker receives what read_unit makes of the control's rows,
    and a copy of the contract, so it cannot alter the controls or the contract. "actual" is the checker's verdict
    after the rules (evidence.after_rules), as for real data, so a control whose rows the data rules forbid cannot
    reach SAT or UNSAT. A control passes only when actual equals its expected verdict. A checker that raises a
    non-Bettong exception, or returns a result that check_claim refuses (no ClaimResult of the control's claim
    and unit), fails its control with actual "ERROR"; a BettongError that the checker raises propagates. Raises
    PreconditionError (no_negative_controls) when no control expects UNSAT, since then the harness cannot show
    that it catches a contradiction, BlockedError (checker_missing), and the errors of read_unit (claim_unknown,
    rows_invalid), compile_rules and decide. spent, a list, receives the number of problems that each "linear"
    control gave the solver. No side effects, but those of decide and on spent.
    """
    if not any(control.expected == Verdict.UNSAT for control in controls):
        raise PreconditionError(
            "no negative control expects UNSAT, so the harness cannot show it catches errors",
            code="no_negative_controls",
            next_action="Add a control with a contradictory input whose expected verdict is UNSAT.",
        )
    rules = compile_contract(contract)
    results = []
    for control in controls:
        data = read_unit(rules, control.claim_id, control.rows)
        out, undated = left_out(rules, control.claim_id, control.rows)
        if undated:
            data = replace(data, reason=data.reason or "no_date")
        if rules.claims[control.claim_id].readings:
            values = {table: [row["values"] for row in found] for table, found in control.rows.items()}
            timeout = contract["solver"]["timeout_seconds"]
            decision = (
                NO_DATE
                if undated
                else decide(
                    dated_rules(rules, control.claim_id, out),
                    control.claim_id,
                    values,
                    timeout_seconds=timeout,
                )
            )
            if spent is not None:
                spent.append(solver_work(decision)[0])
            actual = declared_verdict(data, decision).value
            passed = actual == control.expected
        else:
            if checker is None:
                raise checker_missing()
            claim: Any
            try:
                claim = checker(control.claim_id, control.unit_ref, data.rows, deepcopy(contract))
            except BettongError:
                raise
            except Exception:
                claim = None
            try:  # the same result that the pipeline would take
                subject = {"ref": control.unit_ref, "grain": {"claim_id": control.claim_id}}
                check_claim(claim, contract, subject)
                actual = after_rules(claim, data).value
                passed = actual == control.expected
            except Exception:
                actual, passed = "ERROR", False
        results.append(
            {
                "name": control.name,
                "claim_id": control.claim_id,
                "expected": str(control.expected),
                "actual": actual,
                "passed": passed,
            }
        )
    return results


def qualify(*, golden: Sequence[RegressionCase], controls: Sequence[Mapping[str, Any]]) -> GateResult:
    """Return the regression gate: every golden case must pass and every control must pass.

    Failures are collected, never raised. Codes: golden_regression (a failed golden case, or no golden
    cases at all) and negative_control_failed (a failed control, no control that expects UNSAT, or a claim of
    the cases and controls without a golden case or control that expects UNSAT, or without one that expects
    SAT: a rule broken for one claim would otherwise hide behind another). Each failure is
    {"code", "next_action"}. No side effects.
    """
    failures: list[dict[str, str]] = []
    if not golden:
        failures.append(
            {
                "code": "golden_regression",
                "next_action": "Add golden units to regression.expected in a new contract version.",
            }
        )
    for case in golden:
        if not case.passed:
            failures.append(
                {
                    "code": "golden_regression",
                    "next_action": f"Restore a golden unit of claim {case.claim_id!r} to {case.expected!r}, "
                    "or make a new contract version.",
                }
            )
    outcomes = {(case.claim_id, case.expected) for case in golden}
    outcomes |= {(control["claim_id"], control["expected"]) for control in controls}
    for claim_id in sorted({claim_id for claim_id, _ in outcomes}):
        for verdict in (Verdict.SAT, Verdict.UNSAT):
            if (claim_id, verdict) not in outcomes:
                failures.append(
                    {
                        "code": "negative_control_failed",
                        "next_action": f"Add a control or golden unit of claim {claim_id!r} whose expected "
                        f"verdict is {verdict.value}.",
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
