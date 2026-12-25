"""Golden regression, negative controls and the qualification gate.

Golden files live in pytest's tmp_path and their hashes come from hashlib. Assertions use error
codes only.
"""

import copy
import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from instances import contract, with_value

from bettong.errors import BettongError, BlockedError, PreconditionError, ValidationError
from bettong.regression import NegativeControl, RegressionCase, check_golden, qualify, run_negative_controls
from bettong.solver import Verdict

GOLDEN = b'{"claims": "synthetic golden witness"}'
GOLDEN_SHA = hashlib.sha256(GOLDEN).hexdigest()


def refused(code: str, call: Callable[[], object]) -> None:
    with pytest.raises(BettongError) as caught:
        call()
    assert caught.value.code == code


def golden_contract(expected: Mapping[str, str]) -> dict[str, Any]:
    doc = with_value(contract(), ["regression", "golden_sha256"], GOLDEN_SHA)
    return with_value(doc, ["regression", "expected"], dict(expected))


@pytest.fixture
def golden(tmp_path: Path) -> Path:
    path = tmp_path / "golden.json"
    path.write_bytes(GOLDEN)
    return path


class Spy:
    """Records every call to an evaluation callable and returns a fixed mapping."""

    def __init__(self, result: Mapping[str, str] | None = None) -> None:
        self.result = dict(result or {})
        self.calls = 0

    def __call__(self, path: Path) -> dict[str, str]:
        self.calls += 1
        return dict(self.result)


# check_golden


def test_matching_outcomes_pass_and_cases_are_sorted(golden: Path) -> None:
    doc = golden_contract({"zeta": "UNSAT", "alpha": "SAT"})
    spy = Spy({"alpha": "SAT", "zeta": "UNSAT"})
    cases = check_golden(doc, golden, spy)
    assert spy.calls == 1
    assert cases == [RegressionCase("alpha", "SAT", "SAT"), RegressionCase("zeta", "UNSAT", "UNSAT")]
    assert all(case.passed for case in cases)


@pytest.mark.parametrize(
    ("expected", "reported", "actual"),
    [
        pytest.param("SAT", "UNSAT", "UNSAT", id="changed-outcome"),
        pytest.param("SAT", "UNKNOWN", "UNKNOWN", id="changed-to-inconclusive"),
        pytest.param("SAT", None, "MISSING", id="unreported-claim"),
        pytest.param("MISSING", None, "MISSING", id="unreported-when-contract-expects-missing"),
    ],
)
def test_drifted_or_unreported_outcome_fails_its_case(
    golden: Path, expected: str, reported: str | None, actual: str
) -> None:
    doc = golden_contract({"count": expected})
    cases = check_golden(doc, golden, Spy({} if reported is None else {"count": reported}))
    assert [(case.expected, case.actual, case.passed) for case in cases] == [(expected, actual, False)]


@pytest.mark.parametrize(
    ("expected", "actual", "passed"),
    [
        pytest.param("SAT", "SAT", True, id="equal"),
        pytest.param("SAT", "UNSAT", False, id="different"),
        pytest.param("MISSING", "MISSING", False, id="missing-never-passes"),
        pytest.param("SAT", "MISSING", False, id="missing-against-expected"),
    ],
)
def test_case_passes_only_when_reported_and_equal(expected: str, actual: str, passed: bool) -> None:
    assert RegressionCase("count", expected, actual).passed is passed


def test_golden_file_that_changed_stops_before_evaluation(golden: Path) -> None:
    doc = golden_contract({"count": "SAT"})
    golden.write_bytes(GOLDEN + b" ")
    spy = Spy({"count": "SAT"})
    refused("golden_drift", lambda: check_golden(doc, golden, spy))
    assert spy.calls == 0


def test_missing_golden_file_stops_before_evaluation(tmp_path: Path) -> None:
    doc = golden_contract({"count": "SAT"})
    spy = Spy({"count": "SAT"})
    refused("file_missing", lambda: check_golden(doc, tmp_path / "absent.json", spy))
    assert spy.calls == 0


def test_golden_path_that_is_a_directory_is_unreadable(tmp_path: Path) -> None:
    doc = golden_contract({"count": "SAT"})
    spy = Spy({"count": "SAT"})
    refused("file_unreadable", lambda: check_golden(doc, tmp_path, spy))
    assert spy.calls == 0


def test_claim_the_contract_does_not_expect_is_refused(golden: Path) -> None:
    doc = golden_contract({"count": "SAT"})
    refused("unexpected_claim", lambda: check_golden(doc, golden, Spy({"count": "SAT", "extra": "SAT"})))


# run_negative_controls

COMPATIBLE = NegativeControl("compatible", [{"bad": False}], {}, Verdict.SAT)
CONTRADICTION = NegativeControl("contradiction", [{"bad": True}], {}, Verdict.UNSAT)


def checker_by_observation(
    observations: list[dict[str, Any]], reported: dict[str, Any], doc: Any
) -> dict[str, str]:
    """A correct checker for the two controls above: any bad observation is a contradiction."""
    return {"verdict": "UNSAT" if any(item.get("bad") for item in observations) else "SAT"}


def test_correct_checker_passes_every_control() -> None:
    results = run_negative_controls(checker_by_observation, [CONTRADICTION, COMPATIBLE], {})
    assert results == [
        {"name": "contradiction", "expected": "UNSAT", "actual": "UNSAT", "passed": True},
        {"name": "compatible", "expected": "SAT", "actual": "SAT", "passed": True},
    ]


def test_checker_that_always_says_sat_fails_the_contradiction_control() -> None:
    results = run_negative_controls(lambda obs, rep, doc: {"verdict": "SAT"}, [CONTRADICTION, COMPATIBLE], {})
    by_name = {item["name"]: item for item in results}
    assert by_name["contradiction"]["passed"] is False
    assert by_name["contradiction"]["actual"] == "SAT"
    assert by_name["compatible"]["passed"] is True
    gate = qualify(golden=[RegressionCase("count", "SAT", "SAT")], controls=results)
    assert not gate.passed
    assert [failure["code"] for failure in gate.failures] == ["negative_control_failed"]


def boom(observations: list[dict[str, Any]], reported: dict[str, Any], doc: Any) -> dict[str, str]:
    raise ValueError("checker crashed")


@pytest.mark.parametrize(
    "crashing",
    [
        pytest.param(boom, id="raises"),
        pytest.param(lambda obs, rep, doc: {}, id="no-verdict-key"),
        pytest.param(lambda obs, rep, doc: None, id="returns-none"),
    ],
)
@pytest.mark.parametrize("expected", [Verdict.UNSAT, Verdict.ERROR], ids=["expects-unsat", "expects-error"])
def test_crashing_checker_fails_its_control(crashing: Callable[..., Any], expected: Verdict) -> None:
    control = NegativeControl("probe", [], {}, expected)
    anchor = NegativeControl("contradiction", [], {}, Verdict.UNSAT)
    results = run_negative_controls(crashing, [control, anchor], {})
    assert results[0] == {"name": "probe", "expected": str(expected), "actual": "ERROR", "passed": False}


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValidationError("bad input", code="claim_invalid"), id="validation"),
        pytest.param(PreconditionError("no binary", code="redecider_missing"), id="precondition"),
        pytest.param(BlockedError("busy", code="store_locked"), id="blocked"),
    ],
)
def test_bettong_error_from_checker_propagates(error: BettongError) -> None:
    def raising(obs: list[dict[str, Any]], rep: dict[str, Any], doc: Any) -> dict[str, str]:
        raise error

    refused(error.code, lambda: run_negative_controls(raising, [CONTRADICTION], {}))


@pytest.mark.parametrize(
    "controls",
    [
        pytest.param([], id="empty"),
        pytest.param([COMPATIBLE], id="sat-only"),
    ],
)
def test_controls_without_an_unsat_case_are_refused(controls: list[NegativeControl]) -> None:
    spy = Spy()

    def checker(obs: list[dict[str, Any]], rep: dict[str, Any], doc: Any) -> dict[str, str]:
        spy.calls += 1
        return {"verdict": "SAT"}

    refused("no_negative_controls", lambda: run_negative_controls(checker, controls, {}))
    assert spy.calls == 0


# qualify


def test_qualify_passes_when_every_case_and_control_passes() -> None:
    controls = run_negative_controls(checker_by_observation, [CONTRADICTION, COMPATIBLE], {})
    gate = qualify(golden=[RegressionCase("count", "SAT", "SAT")], controls=controls)
    assert gate.passed is True
    assert gate.failures == ()


def test_checker_that_always_says_unsat_cannot_qualify() -> None:
    results = run_negative_controls(lambda obs, rep, doc: {"verdict": "UNSAT"}, [CONTRADICTION], {})
    assert results[0]["passed"] is True
    gate = qualify(golden=[RegressionCase("count", "UNSAT", "UNSAT")], controls=results)
    assert gate.passed is False
    assert [failure["code"] for failure in gate.failures] == ["negative_control_failed"]
    assert "SAT" in gate.failures[0]["next_action"]


def test_checker_gets_copies_of_the_controls_and_contract() -> None:
    control = NegativeControl("contradiction", [{"bad": True}], {"count": "3"}, Verdict.UNSAT)
    doc: dict[str, Any] = {"investigation": "widgets-demo"}
    before = copy.deepcopy((control.observations, control.reported, doc))

    def meddle(observations: Any, reported: Any, contract: Any) -> dict[str, str]:
        observations[0]["bad"] = False
        reported["count"] = "9"
        contract["investigation"] = "other"
        return {"verdict": "UNSAT"}

    results = run_negative_controls(meddle, [control], doc)
    assert results[0]["passed"] is True
    assert (control.observations, control.reported, doc) == before


def test_qualify_collects_every_failure_at_once() -> None:
    gate = qualify(
        golden=[RegressionCase("ok", "SAT", "SAT"), RegressionCase("drift", "SAT", "UNSAT")],
        controls=[{"name": "wrong", "expected": "SAT", "actual": "UNSAT", "passed": False}],
    )
    assert gate.passed is False
    codes = sorted(failure["code"] for failure in gate.failures)
    assert codes == ["golden_regression", "negative_control_failed", "negative_control_failed"]


def test_qualify_failures_carry_a_code_and_a_next_action() -> None:
    gate = qualify(golden=[], controls=[])
    assert gate.passed is False
    assert all(set(failure) == {"code", "next_action"} for failure in gate.failures)
    assert all(failure["next_action"] for failure in gate.failures)


@pytest.mark.parametrize(
    ("golden", "controls", "codes"),
    [
        pytest.param(
            [],
            [{"name": "u", "expected": "UNSAT", "actual": "UNSAT", "passed": True}],
            ["golden_regression", "negative_control_failed"],
            id="no-golden",
        ),
        pytest.param(
            [RegressionCase("count", "UNSAT", "UNSAT")],
            [{"name": "u", "expected": "UNSAT", "actual": "UNSAT", "passed": True}],
            ["negative_control_failed"],
            id="no-sat-expectation",
        ),
        pytest.param(
            [RegressionCase("count", "SAT", "SAT")],
            [{"name": "s", "expected": "SAT", "actual": "SAT", "passed": True}],
            ["negative_control_failed"],
            id="no-unsat-control",
        ),
        pytest.param(
            [RegressionCase("count", "SAT", "MISSING")],
            [{"name": "u", "expected": "UNSAT", "actual": "UNSAT", "passed": True}],
            ["golden_regression"],
            id="unreported-golden-claim",
        ),
        pytest.param(
            [RegressionCase("count", "SAT", "SAT")],
            [{"name": "u", "expected": "UNSAT", "actual": "SAT", "passed": True}],
            ["negative_control_failed"],
            id="control-flag-contradicts-its-verdicts",
        ),
        pytest.param(
            [RegressionCase("count", "SAT,UNSAT", "SAT,UNSAT")],
            [{"name": "u", "expected": "UNSAT", "actual": "UNSAT", "passed": True}],
            [],
            id="several-units-with-a-sat-outcome",
        ),
        pytest.param(
            [RegressionCase("count", "UNSAT,UNSAT", "UNSAT,UNSAT")],
            [{"name": "u", "expected": "UNSAT", "actual": "UNSAT", "passed": True}],
            ["negative_control_failed"],
            id="several-units-without-a-sat-outcome",
        ),
    ],
)
def test_each_gate_condition_fails_on_its_own(
    golden: list[RegressionCase], controls: list[dict[str, Any]], codes: list[str]
) -> None:
    gate = qualify(golden=golden, controls=controls)
    assert [failure["code"] for failure in gate.failures] == codes
