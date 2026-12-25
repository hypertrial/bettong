"""Golden regression, negative controls and the qualification gate.

Golden files live in pytest's tmp_path and their hashes come from hashlib. Assertions use error
codes only.
"""

import copy
import dataclasses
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
    """The contract whose claims each expect the given verdict of one unit, "g"."""
    doc = with_value(contract(), ["regression", "golden_sha256"], GOLDEN_SHA)
    return with_value(doc, ["regression", "expected"], {name: {"g": v} for name, v in expected.items()})


def case(claim_id: str, expected: str, actual: str, unit_ref: str = "g") -> RegressionCase:
    return RegressionCase(claim_id, unit_ref, expected, actual)


@pytest.fixture
def golden(tmp_path: Path) -> Path:
    path = tmp_path / "golden.json"
    path.write_bytes(GOLDEN)
    return path


class Spy:
    """Records every call to an evaluation callable and returns a fixed mapping, of unit "g" for each claim."""

    def __init__(self, result: Mapping[str, str] | None = None) -> None:
        self.result = dict(result or {})
        self.calls = 0

    def __call__(self, path: Path) -> dict[str, dict[str, str]]:
        self.calls += 1
        return {name: {"g": verdict} for name, verdict in self.result.items()}


# check_golden


def test_matching_outcomes_pass_and_cases_are_sorted(golden: Path) -> None:
    doc = golden_contract({"zeta": "UNSAT", "alpha": "SAT"})
    spy = Spy({"alpha": "SAT", "zeta": "UNSAT"})
    cases = check_golden(doc, golden, spy)
    assert spy.calls == 1
    assert cases == [case("alpha", "SAT", "SAT"), case("zeta", "UNSAT", "UNSAT")]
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
    assert case("count", expected, actual).passed is passed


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
    refused("unexpected_unit", lambda: check_golden(doc, golden, Spy({"count": "SAT", "extra": "SAT"})))


def test_unit_the_claim_does_not_list_is_refused(golden: Path) -> None:
    doc = golden_contract({"count": "SAT"})
    found = {"count": {"g": "SAT", "h": "SAT"}}
    refused("unexpected_unit", lambda: check_golden(doc, golden, lambda path: found))


# run_negative_controls


def control_rows(kind: str) -> dict[str, list[dict[str, Any]]]:
    """The rows of one unit for contract(): a published count of one, and one widget of that kind."""
    return {
        "published": [{"ref": "row 1", "values": {"count": "1"}}],
        "records": [{"ref": "row 2", "values": {"n": "1", "kind": kind}}],
    }


def control(name: str, kind: str, expected: Verdict) -> NegativeControl:
    return NegativeControl(name, "count", "g", control_rows(kind), expected)


COMPATIBLE = control("compatible", "good", Verdict.SAT)
CONTRADICTION = control("contradiction", "bad", Verdict.UNSAT)


def answer(verdict: str, **changes: Any) -> dict[str, Any]:
    """A ClaimResult of claim "count" of unit "g"."""
    return {
        "unit_ref": "g",
        "claim_id": "count",
        "verdict": verdict,
        "recomputed": {"count": "1"},
        "subclaims": [],
        "assumptions": [],
        "derivation": {"kind": "smtlib", "payload": "(assert true)"},
        "population": {"expected": 1, "observed": 1},
        **changes,
    }


def checker_by_observation(claim_id: str, unit_ref: str, rows: Any, doc: Any) -> dict[str, Any]:
    """A correct checker for the two controls above: any bad widget is a contradiction."""
    bad = any(row["values"]["kind"]["value"] == "bad" for row in rows["records"])
    return answer("UNSAT" if bad else "SAT")


def test_correct_checker_passes_every_control() -> None:
    results = run_negative_controls(checker_by_observation, [CONTRADICTION, COMPATIBLE], contract())
    assert results == [
        {
            "name": "contradiction",
            "claim_id": "count",
            "expected": "UNSAT",
            "actual": "UNSAT",
            "passed": True,
        },
        {"name": "compatible", "claim_id": "count", "expected": "SAT", "actual": "SAT", "passed": True},
    ]


def test_checker_that_always_says_sat_fails_the_contradiction_control() -> None:
    results = run_negative_controls(
        lambda claim, unit, rows, doc: answer("SAT"), [CONTRADICTION, COMPATIBLE], contract()
    )
    by_name = {item["name"]: item for item in results}
    assert by_name["contradiction"]["passed"] is False
    assert by_name["contradiction"]["actual"] == "SAT"
    assert by_name["compatible"]["passed"] is True
    gate = qualify(golden=[case("count", "SAT", "SAT")], controls=results)
    assert not gate.passed
    assert [failure["code"] for failure in gate.failures] == ["negative_control_failed"]


def boom(claim_id: str, unit_ref: str, rows: Any, doc: Any) -> dict[str, str]:
    raise ValueError("checker crashed")


@pytest.mark.parametrize(
    "crashing",
    [
        pytest.param(boom, id="raises"),
        pytest.param(lambda claim, unit, rows, doc: {}, id="no-verdict-key"),
        pytest.param(lambda claim, unit, rows, doc: None, id="returns-none"),
    ],
)
@pytest.mark.parametrize("expected", [Verdict.UNSAT, Verdict.ERROR], ids=["expects-unsat", "expects-error"])
def test_crashing_checker_fails_its_control(crashing: Callable[..., Any], expected: Verdict) -> None:
    probe = control("probe", "good", expected)
    results = run_negative_controls(crashing, [probe, CONTRADICTION], contract())
    assert results[0] == {
        "name": "probe",
        "claim_id": "count",
        "expected": str(expected),
        "actual": "ERROR",
        "passed": False,
    }


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValidationError("bad input", code="claim_invalid"), id="validation"),
        pytest.param(PreconditionError("no binary", code="redecider_missing"), id="precondition"),
        pytest.param(BlockedError("busy", code="store_locked"), id="blocked"),
    ],
)
def test_bettong_error_from_checker_propagates(error: BettongError) -> None:
    def raising(claim: str, unit: str, rows: Any, doc: Any) -> dict[str, str]:
        raise error

    refused(error.code, lambda: run_negative_controls(raising, [CONTRADICTION], contract()))


@pytest.mark.parametrize(
    "controls",
    [
        pytest.param([], id="empty"),
        pytest.param([COMPATIBLE], id="sat-only"),
    ],
)
def test_controls_without_an_unsat_case_are_refused(controls: list[NegativeControl]) -> None:
    spy = Spy()

    def checker(claim: str, unit: str, rows: Any, doc: Any) -> dict[str, str]:
        spy.calls += 1
        return answer("SAT")

    refused("no_negative_controls", lambda: run_negative_controls(checker, controls, contract()))
    assert spy.calls == 0


# qualify


def test_qualify_passes_when_every_case_and_control_passes() -> None:
    controls = run_negative_controls(checker_by_observation, [CONTRADICTION, COMPATIBLE], contract())
    gate = qualify(golden=[case("count", "SAT", "SAT")], controls=controls)
    assert gate.passed is True
    assert gate.failures == ()


def test_checker_that_always_says_unsat_cannot_qualify() -> None:
    results = run_negative_controls(
        lambda claim, unit, rows, doc: answer("UNSAT"), [CONTRADICTION], contract()
    )
    assert results[0]["passed"] is True
    gate = qualify(golden=[case("count", "UNSAT", "UNSAT")], controls=results)
    assert gate.passed is False
    assert [failure["code"] for failure in gate.failures] == ["negative_control_failed"]
    assert "SAT" in gate.failures[0]["next_action"]


def test_checker_gets_copies_of_the_controls_and_contract() -> None:
    probe = control("contradiction", "bad", Verdict.UNSAT)
    doc = contract()
    before = copy.deepcopy((probe.rows, doc))

    def meddle(claim_id: str, unit_ref: str, rows: Any, received: Any) -> dict[str, str]:
        rows["records"][0]["values"]["kind"]["value"] = "good"
        rows["records"][0]["ref"] = "changed"
        rows["published"].clear()
        received["investigation"] = "other"
        return answer("UNSAT")

    results = run_negative_controls(meddle, [probe], doc)
    assert results[0]["passed"] is True
    assert (probe.rows, doc) == before


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"claim_id": "no-such-claim"}, "claim_unknown"),
        ({"rows": {"elsewhere": []}}, "rows_invalid"),
        ({"rows": {"published": [{"ref": "row 1", "values": {"count": 1}}]}}, "rows_invalid"),
        ({"rows": {"published": [{"ref": "", "values": {"count": "1"}}]}}, "rows_invalid"),
    ],
    ids=["claim", "table", "not-text", "empty-ref"],
)
def test_a_control_of_the_wrong_shape_is_refused(changes: dict[str, Any], code: str) -> None:
    wrong = dataclasses.replace(CONTRADICTION, **changes)
    refused(code, lambda: run_negative_controls(checker_by_observation, [wrong], contract()))


@pytest.mark.parametrize(
    ("verdict", "published", "observed", "actual"),
    [
        ("UNSAT", "", 1, "UNAVAILABLE"),
        ("SAT", "", 1, "UNAVAILABLE"),
        ("UNSAT", "1", 0, "UNKNOWN"),
        ("ERROR", "", 1, "ERROR"),
    ],
    ids=["blank", "blank sat", "counts differ", "error stays"],
)
def test_a_control_is_judged_after_the_rules(
    verdict: str, published: str, observed: int, actual: str
) -> None:
    rows = {**control_rows("bad"), "published": [{"ref": "row 1", "values": {"count": published}}]}
    probe = dataclasses.replace(CONTRADICTION, rows=rows)
    said = answer(verdict, population={"expected": 1, "observed": observed})
    (result,) = run_negative_controls(lambda *_: said, [probe], contract())
    assert (result["actual"], result["passed"]) == (actual, False)
    gate = qualify(golden=[case("count", "SAT", "SAT")], controls=[result])
    assert "negative_control_failed" in {failure["code"] for failure in gate.failures}


@pytest.mark.parametrize(
    "said",
    [
        {"verdict": "UNSAT", "recomputed": {"count": "1"}, "population": {"expected": 1, "observed": 1}},
        answer("UNSAT", unit_ref="h"),
        answer("UNSAT", claim_id="other"),
        answer("UNSAT", population={"expected": 1}),
        answer("UNSAT", population={"expected": 0, "observed": 0}),
        answer("UNSAT", derivation={"kind": "smtlib", "payload": " "}),
    ],
    ids=["parts only", "unit", "claim", "population", "empty population", "payload"],
)
def test_a_control_takes_only_what_the_pipeline_would_take(said: dict[str, Any]) -> None:
    (result,) = run_negative_controls(lambda *_: said, [CONTRADICTION], contract())
    assert (result["actual"], result["passed"]) == ("ERROR", False)


def test_qualify_collects_every_failure_at_once() -> None:
    gate = qualify(
        golden=[case("count", "SAT", "SAT"), case("count", "UNSAT", "SAT", "drifted")],
        controls=[
            {"name": "wrong", "claim_id": "count", "expected": "SAT", "actual": "UNSAT", "passed": False}
        ],
    )
    assert gate.passed is False
    codes = sorted(failure["code"] for failure in gate.failures)
    assert codes == ["golden_regression", "negative_control_failed", "negative_control_failed"]


def test_qualify_failures_carry_a_code_and_a_next_action() -> None:
    gate = qualify(golden=[], controls=[])
    assert gate.passed is False
    assert all(set(failure) == {"code", "next_action"} for failure in gate.failures)
    assert all(failure["next_action"] for failure in gate.failures)


def judged(expected: str, actual: str, *, name: str, claim_id: str = "count") -> dict[str, Any]:
    return {"name": name, "claim_id": claim_id, "expected": expected, "actual": actual, "passed": True}


CAUGHT = judged("UNSAT", "UNSAT", name="u")


@pytest.mark.parametrize(
    ("golden", "controls", "codes"),
    [
        pytest.param([], [CAUGHT], ["golden_regression", "negative_control_failed"], id="no-golden"),
        pytest.param(
            [case("count", "UNSAT", "UNSAT")], [CAUGHT], ["negative_control_failed"], id="no-sat-expectation"
        ),
        pytest.param(
            [case("count", "SAT", "SAT")],
            [judged("SAT", "SAT", name="s")],
            [
                "negative_control_failed",
                "negative_control_failed",
            ],  # no UNSAT control, and none for the claim
            id="no-unsat-control",
        ),
        pytest.param(
            [case("count", "SAT", "MISSING")], [CAUGHT], ["golden_regression"], id="unreported-golden-claim"
        ),
        pytest.param(
            [case("count", "SAT", "SAT")],
            [judged("UNSAT", "SAT", name="u")],
            ["negative_control_failed"],
            id="control-flag-contradicts-its-verdicts",
        ),
        pytest.param(
            [case("count", "SAT", "SAT"), case("count", "UNSAT", "UNSAT", "h")],
            [CAUGHT],
            [],
            id="several-units-with-a-sat-outcome",
        ),
        pytest.param(
            [case("count", "UNSAT", "UNSAT"), case("count", "UNSAT", "UNSAT", "h")],
            [CAUGHT],
            ["negative_control_failed"],
            id="several-units-without-a-sat-outcome",
        ),
        pytest.param(
            [case("count", "SAT", "SAT"), case("mean", "SAT", "SAT")],
            [CAUGHT],
            ["negative_control_failed"],
            id="one-claim-without-an-unsat-expectation",
        ),
        pytest.param(
            [case("count", "SAT", "SAT"), case("mean", "UNSAT", "UNSAT")],
            [CAUGHT],
            ["negative_control_failed"],
            id="one-claim-without-a-sat-expectation",
        ),
    ],
)
def test_each_gate_condition_fails_on_its_own(
    golden: list[RegressionCase], controls: list[dict[str, Any]], codes: list[str]
) -> None:
    gate = qualify(golden=golden, controls=controls)
    assert [failure["code"] for failure in gate.failures] == codes
