"""The promotion gate: every fault is refused, collected and explained.

Each test starts from one valid case, a dict of
can_promote's five arguments. gate() checks on every call what must hold for all results.
"""

import copy
from collections.abc import Iterator, Sequence
from dataclasses import fields, replace
from typing import Any

import pytest
from instances import ALL_STATEMENTS, DIGEST_A, DIGEST_B, attestation, with_value, without

from bettong.audit import tally
from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.policy import Policy, can_promote, unexamined_claims
from bettong.testing import exploratory_contract, frozen_contract

ARGUMENTS = ("contract", "audit", "regression_results", "attestation", "policy")
NOT_REPLICATED = [name for name in ALL_STATEMENTS if name != "independent_replicated"]
MEAN = {"claim_id": "mean", "expected": "SAT", "actual": "SAT"}
COUNT = {"claim_id": "count", "expected": "UNSAT", "actual": "UNSAT"}
CAUGHT = {"name": "wrong mean", "expected": "UNSAT", "actual": "UNSAT", "passed": True}
CONSISTENT = {"name": "right mean", "expected": "SAT", "actual": "SAT", "passed": True}
GOLDEN = ("regression_results", "golden")
CONTROLS = ("regression_results", "controls")


def contract(**changes: Any) -> dict[str, Any]:
    """Return a sealed frozen contract with two golden claims; dict changes are merged one level deep."""
    base = exploratory_contract(
        claims=[{"id": name, "description": name, "population_id": "widgets"} for name in ("mean", "count")]
    )
    base["regression"]["expected"] = {"mean": "SAT", "count": "UNSAT"}
    merged = {key: {**base[key], **new} if isinstance(new, dict) else new for key, new in changes.items()}
    return frozen_contract(**{**base, "mode": "frozen", **merged})


def valid(
    document: dict[str, Any] | None = None,
    verdicts: Sequence[str] = ("SAT", "UNSAT", "SAT"),
    *,
    missing: int = 0,
    kind: str = "confirmation",
    statements: Sequence[str] = NOT_REPLICATED,
) -> dict[str, Any]:
    """Return consistent arguments for document: one row per verdict, and honestly counted missing units."""
    document = document or contract()
    rows = [
        {"unit_ref": f"u{n}", "source_sha256": DIGEST_A, "verdict": verdict, "evidence_digest": f"{n:064x}"}
        for n, verdict in enumerate(verdicts)
    ]
    counts = tally(rows, [f"u{n}" for n in range(len(rows) + missing)])
    return {
        "contract": document,
        "audit": {
            "schema": "bettong.audit-report/1",
            "investigation": document["investigation"],
            "contract_content_sha256": document["content_sha256"],
            "frame": {"kind": kind, "expected_units": counts["expected"], "window": "all"},
            "counts": counts,
            "rows": rows,
            "inputs": {"feed": DIGEST_A},
            "generated_by": {"actor": "agent-operator", "bettong_version": "1.0.0"},
        },
        "regression_results": {"golden": [MEAN, COUNT], "controls": [CAUGHT, CONSISTENT]},
        "attestation": {**attestation(), "statements": list(statements)},
        "policy": Policy.from_contract(document),
    }


def gate(case: dict[str, Any]) -> set[str]:
    """Return the failure codes, after checking the result's form and that no argument was changed."""
    before = copy.deepcopy(case)
    result = can_promote(**case)
    assert case == before
    assert result.passed is (not result.failures)
    for failure in result.failures:
        assert set(failure) == {"code", "next_action"}
        assert all(isinstance(text, str) and text.strip() for text in failure.values())
    return {failure["code"] for failure in result.failures}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(valid(), id="one contradictory unit"),
        pytest.param(valid(verdicts=["UNSAT"] * 3), id="all contradictory"),
        pytest.param(valid(contract(mode="prospective", version=2), kind="prospective"), id="prospective"),
        pytest.param(valid(statements=ALL_STATEMENTS), id="statement that is not needed"),
    ],
)
def test_valid_case_passes(case: dict[str, Any]) -> None:
    assert gate(case) == set()


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        (("audit", "contract_content_sha256"), DIGEST_B, "contract_mismatch"),
        (("audit", "investigation"), "other-widgets", "contract_mismatch"),
        (("audit", "frame", "kind"), "discovery", "contract_mismatch"),
        (("audit", "frame", "kind"), "prospective", "contract_mismatch"),
        (("audit", "frame", "expected_units"), 2, "count_mismatch"),
        (("audit", "frame", "expected_units"), 4, "missing_units"),
        *((("audit", "counts", name), 9, "count_mismatch") for name in tally([], [])),
        (("audit", "rows", 1, "unit_ref"), "u0", "duplicate_unit"),
        (("audit", "rows", 1, "evidence_digest"), f"{0:064x}", "duplicate_evidence"),
        (GOLDEN, [], "golden_regression"),
        (GOLDEN, [MEAN], "golden_regression"),
        (GOLDEN, [MEAN, COUNT, {**MEAN, "claim_id": "extra"}], "golden_regression"),
        (GOLDEN, [MEAN, COUNT, MEAN], "golden_regression"),
        (GOLDEN, [MEAN, {**COUNT, "expected": "SAT", "actual": "SAT"}], "golden_regression"),
        (GOLDEN, [MEAN, {**COUNT, "actual": "SAT"}], "golden_regression"),
        (GOLDEN, [MEAN, {**COUNT, "actual": "MISSING"}], "golden_regression"),
        (GOLDEN, [MEAN, {**COUNT, "actual": "SAT", "passed": True}], "golden_regression"),
        (CONTROLS, [], "negative_control_failed"),
        (CONTROLS, [CONSISTENT], "negative_control_failed"),
        (CONTROLS, [CAUGHT, {**CAUGHT, "actual": "SAT", "passed": False}], "negative_control_failed"),
        (CONTROLS, [CAUGHT, {**CAUGHT, "actual": "SAT"}], "negative_control_failed"),
        (CONTROLS, [CAUGHT, {**CAUGHT, "passed": False}], "negative_control_failed"),
        (("attestation",), None, "attestation_missing"),
        *((("attestation", "actor", "role"), r, "not_verifier") for r in ("operator", "falsifier", "x")),
    ],
    ids=lambda value: str(value)[:60],
)
def test_one_changed_value_is_refused(path: tuple[str | int, ...], value: Any, code: str) -> None:
    assert code in gate(with_value(valid(), path, value))


@pytest.mark.parametrize(
    ("case", "code"),
    [
        (valid(contract(policy={"publish": False})), "publish_disabled"),
        (valid(contract(mode="exploratory"), kind="discovery"), "exploratory_not_promotable"),
        (valid(verdicts=["SAT", "SAT", "ERROR"]), "blocked_units"),
        (valid(missing=1), "missing_units"),  # honestly counted, coverage 3/4: no other code applies
        (valid(verdicts=["SAT", "SAT", "UNKNOWN"]), "inconclusive_overrun"),
        (valid(verdicts=["SAT", "UNAVAILABLE"]), "coverage_below_minimum"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_consistent_case_that_misses_one_gate_fails_only_that_gate(case: dict[str, Any], code: str) -> None:
    assert gate(case) == {code}


@pytest.mark.parametrize("name", [field.name for field in fields(Policy)])
def test_policy_that_is_not_the_contracts_is_refused(name: str) -> None:
    case = valid()
    now = getattr(case["policy"], name)
    other = not now if isinstance(now, bool) else now + 1 if isinstance(now, int) else (*now, "x.example")
    codes = gate({**case, "policy": replace(case["policy"], **{name: other})})
    assert codes == {"contract_mismatch"} | ({"publish_disabled"} if name == "publish_enabled" else set())


def test_policy_cannot_allow_publishing_that_the_contract_forbids() -> None:
    case = valid(contract(policy={"publish": False}))
    case["policy"] = replace(case["policy"], publish_enabled=True)
    assert gate(case) == {"publish_disabled", "contract_mismatch"}


def test_checker_that_only_ever_answers_unsat_is_refused() -> None:
    case = valid(contract(regression={"expected": {"mean": "UNSAT", "count": "UNSAT"}}))
    case = with_value(case, GOLDEN, [{**MEAN, "expected": "UNSAT", "actual": "UNSAT"}, COUNT])
    assert gate(case) == set()  # the CONSISTENT control still expects SAT
    assert gate(with_value(case, CONTROLS, [CAUGHT])) == {"negative_control_failed"}


@pytest.mark.parametrize(
    ("minimum", "verdicts", "codes"),
    [
        ("2/3", ["SAT", "UNSAT", "UNAVAILABLE"], set()),
        (
            "66666666666666666667/100000000000000000000",
            ["SAT", "UNSAT", "UNAVAILABLE"],
            {"coverage_below_minimum"},
        ),
        ("1", ["SAT", "UNSAT"], set()),
        ("0", ["UNAVAILABLE"], set()),
    ],
    ids=["exactly at", "2/3 is just below", "full", "zero"],
)
def test_coverage_boundary_is_exact(minimum: str, verdicts: list[str], codes: set[str]) -> None:
    assert gate(valid(contract(promotion={"min_coverage": minimum}), verdicts)) == codes


@pytest.mark.parametrize(
    ("verdicts", "codes"),
    [(["UNKNOWN", "TIMEOUT"], set()), (["UNKNOWN", "TIMEOUT", "UNKNOWN"], {"inconclusive_overrun"})],
    ids=["at the maximum", "one above"],
)
def test_inconclusive_boundary(verdicts: list[str], codes: set[str]) -> None:
    document = contract(promotion={"max_inconclusive": 2})
    assert gate(valid(document, ["SAT"] * 6 + verdicts)) == codes


def test_empty_frame_never_passes() -> None:
    assert "coverage_below_minimum" in gate(valid(verdicts=[]))
    assert gate(valid(contract(promotion={"min_coverage": "0"}), []))


def test_attestation_is_needed_even_when_the_contract_does_not_ask() -> None:
    case = valid(contract(policy={"requires_verifier_attestation": False}))
    assert gate(case) == set()
    assert gate({**case, "attestation": None}) == {"attestation_missing"}
    assert gate(with_value(case, ("attestation", "actor", "role"), "operator")) == {"not_verifier"}


@pytest.mark.parametrize("missing", ALL_STATEMENTS)
def test_each_needed_statement_is_required(missing: str) -> None:
    case = valid(contract(promotion={"require_independent_replication": True}), statements=ALL_STATEMENTS)
    assert gate(case) == set()
    stated = [name for name in ALL_STATEMENTS if name != missing]
    assert gate(with_value(case, ("attestation", "statements"), stated)) == {"attestation_incomplete"}


@pytest.mark.parametrize(
    ("promotion", "required", "engine", "needed"),
    [
        (False, False, "none", False),
        (True, False, "none", True),
        (False, True, "lean", False),
        (True, True, "lean", True),
        (False, True, "second-implementation", True),
        (False, False, "second-implementation", False),
        (False, True, "both", True),
        (False, False, "both", False),
    ],
)
def test_replication_statement_is_needed_exactly_when_replication_is(
    promotion: bool, required: bool, engine: str, needed: bool
) -> None:
    independent = {"required": required, "engine": engine, "command": ["recheck"], "timeout_seconds": 10}
    document = contract(
        promotion={"require_independent_replication": promotion}, solver={"independent": independent}
    )
    assert gate(valid(document, statements=ALL_STATEMENTS)) == set()
    assert gate(valid(document)) == ({"attestation_incomplete"} if needed else set())


# Several faults


def broken() -> tuple[dict[str, Any], dict[str, set[str]]]:
    """Return a case with every argument at fault, and the codes that each argument's own faults give."""
    document = contract(mode="exploratory", policy={"publish": False})
    case = valid(document, ["SAT", "ERROR", "UNKNOWN"], missing=1, statements=["coverage_met"])
    case = with_value(case, ("attestation", "actor", "role"), "operator")
    case = with_value(case, GOLDEN, [MEAN, {**COUNT, "actual": "SAT"}])
    case = with_value(case, CONTROLS, [CAUGHT, {**CAUGHT, "actual": "SAT"}])
    case["policy"] = replace(case["policy"], max_objects=0)
    return case, {
        "contract": {"exploratory_not_promotable"},
        "audit": {"missing_units", "blocked_units", "inconclusive_overrun", "coverage_below_minimum"},
        "regression_results": {"golden_regression", "negative_control_failed"},
        "attestation": {"not_verifier", "attestation_incomplete"},
        "policy": {"publish_disabled"},
    }


def test_all_faults_are_reported_together() -> None:
    case, codes = broken()
    assert gate(case) == set().union(*codes.values()) | {"contract_mismatch"}


@pytest.mark.parametrize("name", ARGUMENTS)
def test_one_unusable_argument_does_not_hide_the_faults_of_the_others(name: str) -> None:
    case, codes = broken()
    unjudged = (name, "audit") if name == "contract" else (name,)  # the audit gates need a valid contract
    others = set().union(*(found for argument, found in codes.items() if argument not in unjudged))
    assert others <= gate({**case, name: None})


def test_audit_from_another_contract_does_not_hide_low_coverage() -> None:
    case = with_value(valid(verdicts=["SAT", "UNAVAILABLE"]), ("audit", "contract_content_sha256"), DIGEST_B)
    assert gate(case) == {"contract_mismatch", "coverage_below_minimum"}


# Malformed arguments

JUNK: list[Any] = [
    None, True, -1, 2.0, 10**30, float("nan"), "", "text", "\ud800", b"x", [], [None], [[]], {}, {"x": 1}, {1: 2},
]  # fmt: skip

NOT_ENTRIES: list[Any] = [None, "text", {}, []]


@pytest.mark.parametrize("junk", JUNK, ids=repr)
@pytest.mark.parametrize("name", ARGUMENTS)
def test_junk_argument_fails_the_gate(name: str, junk: Any) -> None:
    assert gate({**valid(), name: junk})


@pytest.mark.parametrize(
    "path",
    [
        ("contract", "content_sha256"),
        ("contract", "promotion"),
        ("audit", "counts", "missing"),
        ("audit", "rows", 0, "evidence_digest"),
        (*GOLDEN, 0, "actual"),
        (*CONTROLS, 0, "passed"),
        GOLDEN,
        CONTROLS,
        ("attestation", "actor"),
        ("attestation", "statements"),
        ("attestation", "subject_digest"),
        ("attestation", "ledger_ref"),
    ],
    ids=lambda path: ".".join(map(str, path)),
)
def test_absent_field_fails_the_gate(path: tuple[str | int, ...]) -> None:
    assert gate(without(valid(), path))


@pytest.mark.parametrize(
    ("path", "entry"),
    [
        *((path, junk) for path in (GOLDEN, CONTROLS) for junk in NOT_ENTRIES),
        (GOLDEN, {**MEAN, "actual": None}),
        (CONTROLS, {**CAUGHT, "actual": None}),
        (CONTROLS, {**CAUGHT, "passed": "yes"}),
        (CONTROLS, {**CAUGHT, "passed": 1}),
    ],
    ids=str,
)
def test_malformed_entry_beside_good_ones_is_not_ignored(path: tuple[str, str], entry: Any) -> None:
    case = valid()
    good = case[path[0]][path[1]]
    code = "golden_regression" if path == GOLDEN else "negative_control_failed"
    assert code in gate(with_value(case, path, [*good, entry]))


@pytest.mark.parametrize("mode", ["exploratory", "frozen"])
def test_contract_that_cannot_be_hashed_fails_the_gate(mode: str) -> None:
    case = with_value(valid(contract(mode=mode)), ("contract", "question"), "\ud800")
    del case["contract"]["content_sha256"]
    assert "not_canonical" in gate(case)


def test_golden_outcomes_are_compared_whatever_a_passed_flag_says() -> None:
    assert gate(with_value(valid(), GOLDEN, [MEAN, {**COUNT, "passed": False}])) == set()


def test_contract_edited_after_sealing_fails_the_gate() -> None:
    case = valid(statements=ALL_STATEMENTS)  # so that no missing statement can be what stops it
    assert gate(with_value(case, ("contract", "promotion", "min_coverage"), "0"))


def paths(node: Any, prefix: tuple[str | int, ...]) -> Iterator[tuple[str | int, ...]]:
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, value in items:
        yield (*prefix, key)
        yield from paths(value, (*prefix, key))


@pytest.mark.parametrize("name", ARGUMENTS[:4])
def test_junk_at_any_depth_never_raises(name: str) -> None:
    case = valid()
    for path in paths(case[name], (name,)):
        for junk in JUNK:
            edited = with_value(case, path, junk)
            if name == "contract" and path[-1] != "content_sha256":
                try:  # reseal, so that the junk itself is judged and not only the broken seal
                    edited["contract"].pop("content_sha256")
                    edited["contract"]["content_sha256"] = digest_of(edited["contract"])
                except BettongError:
                    pass  # junk without a canonical form cannot be sealed
            gate(edited)


# Every claim is examined: a claim with no evidence record is a gate failure, whatever verdict its records give.

TWO_CLAIMS = {"claims": [{"id": "mean"}, {"id": "other"}]}


def _record(claim: str, verdict: str = "SAT") -> dict[str, Any]:
    return {"subject": {"ref": f"{claim}-unit", "grain": {"claim_id": claim}}, "verdict": verdict}


@pytest.mark.parametrize(
    ("records", "missing"),
    [
        pytest.param([_record("mean")], ["other"], id="no-record-for-other"),
        pytest.param([_record("other")], ["mean"], id="no-record-for-mean"),
        pytest.param([], ["mean", "other"], id="no-records"),
        pytest.param([_record("mean"), _record("other")], [], id="both-examined"),
        pytest.param([_record("mean"), _record("other", "UNAVAILABLE")], [], id="unavailable-counts"),
        pytest.param([_record("mean", "UNSAT"), _record("other", "ERROR")], [], id="any-verdict-counts"),
    ],
)
def test_each_claim_without_a_record_is_one_claim_not_examined(
    records: list[dict[str, Any]], missing: list[str]
) -> None:
    failures = unexamined_claims(TWO_CLAIMS, records)
    assert [failure["code"] for failure in failures] == ["claim_not_examined"] * len(missing)
    for claim, failure in zip(missing, failures, strict=True):
        assert f"{claim!r}" in failure["next_action"]
