"""The promotion gate: every fault is refused, collected and explained.

Each test starts from one valid case, a dict of
can_promote's six arguments. gate() checks on every call what must hold for all results.
"""

import copy
from collections.abc import Iterator, Sequence
from dataclasses import fields, replace
from typing import Any

import pytest
from instances import (
    ALL_STATEMENTS,
    DIGEST_A,
    DIGEST_B,
    attestation,
    evidence,
    example_facts,
    second_reader,
    with_value,
    without,
)

from bettong.audit import COUNT_NAMES, build_audit
from bettong.canonical import digest_of, seal_record
from bettong.errors import BettongError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.policy import Policy, can_promote
from bettong.testing import exploratory_contract, frozen_contract

ARGUMENTS = ("contract", "audit", "regression_results", "attestation", "policy", "evidence")
MADE_BY = {
    "package": "bettong",
    "version": "2.0.0",
    "git_revision": "synthetic-revision",
    "actor": {"role": "operator", "agent_id": "agent-operator", "session_id": "session-operator-1"},
}
ZEROS = dict.fromkeys(COUNT_NAMES, 0)
MEAN = {"claim_id": "mean", "unit_ref": "g", "expected": "SAT", "actual": "SAT"}
COUNT = {"claim_id": "count", "unit_ref": "g", "expected": "UNSAT", "actual": "UNSAT"}
# Between them and the golden units, each claim has a case that expects SAT and one that expects UNSAT.
CAUGHT = {"name": "wrong mean", "claim_id": "mean", "expected": "UNSAT", "actual": "UNSAT", "passed": True}
CONSISTENT = {"name": "right count", "claim_id": "count", "expected": "SAT", "actual": "SAT", "passed": True}
GOLDEN = ("regression_results", "golden")
CONTROLS = ("regression_results", "controls")


def contract(**changes: Any) -> dict[str, Any]:
    """Return a sealed frozen contract with two golden claims; dict changes are merged one level deep."""
    (mean,) = exploratory_contract()["claims"]
    base = exploratory_contract(
        claims=[{**mean, "id": name, "description": name} for name in ("mean", "count")]
    )
    base["regression"]["expected"] = {"mean": {"g": "SAT"}, "count": {"g": "UNSAT"}}
    if changes.get("mode") != "exploratory":
        del base["second_reader"]  # a contract that can be promoted takes frozen_contract's
    merged = {key: {**base[key], **new} if isinstance(new, dict) else new for key, new in changes.items()}
    return frozen_contract(**{**base, "mode": "frozen", **merged})


def valid(
    document: dict[str, Any] | None = None,
    verdicts: Sequence[str] = ("SAT", "UNSAT", "SAT"),
    *,
    count: Sequence[str] = ("SAT",),
    missing: int = 0,
    kind: str = "confirmation",
    statements: Sequence[str] = ALL_STATEMENTS,
) -> dict[str, Any]:
    """Return consistent arguments for document: one record of claim "mean" per verdict, one of claim "count"
    per entry of count, over the same units, and honestly counted missing units of "mean".
    """
    document = document or contract()
    packs = [
        [record(document, claim_id, f"u{n}", verdict) for n, verdict in enumerate(found)]
        for claim_id, found in (("count", count), ("mean", verdicts))
        if found
    ]
    pairs = [("mean", f"u{n}") for n in range(len(verdicts) + missing)]
    pairs += [("count", f"u{n}") for n in range(len(count))]
    audit = build_audit(
        contract=document,
        example=example_facts(document),
        frame={"kind": kind, "window": "all"},
        evidence=packs,
        expected_refs=pairs,
        inputs={"feed": DIGEST_A},
        made_by=MADE_BY,
        second_reader=second_reader(document, pairs, [record for pack in packs for record in pack]),
    )
    return {
        "contract": document,
        "audit": audit,
        "regression_results": {"golden": [MEAN, COUNT], "controls": [CAUGHT, CONSISTENT]},
        "attestation": {**attestation(), "statements": list(statements)},
        "policy": Policy.from_contract(document),
        "evidence": packs,
    }


def record(document: dict[str, Any], claim_id: str, unit: str, verdict: str) -> dict[str, Any]:
    made = without(evidence(), ["digest"])
    made |= {
        "investigation": document["investigation"],
        "contract": {"version": document["version"], "content_sha256": document["content_sha256"]},
        "subject": {"ref": unit, "grain": {"claim_id": claim_id}},
        "verdict": verdict,
        "with_late": verdict,
    }
    return seal_record(made)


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
        (("audit", "frame", "expected", "mean"), 2, "count_mismatch"),
        (("audit", "frame", "expected", "mean"), 4, "missing_units"),
        (("audit", "frame", "expected", "extra"), 0, "count_mismatch"),
        *((("audit", "counts", name), 9, "count_mismatch") for name in COUNT_NAMES),
        *((("audit", "claims", "mean", name), 9, "count_mismatch") for name in COUNT_NAMES),
        (("audit", "claims", "extra"), {**ZEROS, "check": "lab"}, "count_mismatch"),
        (("audit", "packs", 1, "claim_id"), "extra", "evidence_mismatch"),
        (("audit", "packs", 1, "records"), 2, "evidence_mismatch"),
        (("audit", "packs", 1, "sha256"), f"{0:064x}", "evidence_mismatch"),
        (("evidence", 1, 1, "subject", "ref"), "u0", "seal_mismatch"),
        (("evidence", 1), [], "evidence_mismatch"),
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
        (valid(verdicts=["SAT", "UNAVAILABLE"]), "claim_coverage_below_minimum"),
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
    case = valid(contract(regression={"expected": {"mean": {"g": "UNSAT"}, "count": {"g": "UNSAT"}}}))
    case = with_value(case, GOLDEN, [{**MEAN, "expected": "UNSAT", "actual": "UNSAT"}, COUNT])
    consistent_mean = {**CONSISTENT, "claim_id": "mean"}
    assert gate(with_value(case, CONTROLS, [CAUGHT, CONSISTENT, consistent_mean])) == set()
    assert gate(with_value(case, CONTROLS, [CAUGHT, CONSISTENT])) == {
        "negative_control_failed"
    }  # no SAT mean
    assert gate(with_value(case, CONTROLS, [CAUGHT])) == {"negative_control_failed"}


@pytest.mark.parametrize(
    ("minimum", "verdicts", "codes"),
    [
        ("2/3", ["SAT", "UNSAT", "UNAVAILABLE"], set()),
        (
            "66666666666666666667/100000000000000000000",
            ["SAT", "UNSAT", "UNAVAILABLE"],
            {"claim_coverage_below_minimum"},
        ),
        ("1", ["SAT", "UNSAT"], set()),
        ("0", ["UNAVAILABLE"], {"claim_coverage_below_minimum"}),
        ("0", ["UNSAT", "UNAVAILABLE"], set()),
    ],
    ids=["exactly at", "2/3 is just below", "full", "zero needs a decided unit", "zero"],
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
    assert "claim_coverage_below_minimum" in gate(valid(verdicts=[], count=[]))
    assert gate(valid(contract(promotion={"min_coverage": "0"}), [], count=[]))


def test_attestation_is_needed_even_when_the_contract_does_not_ask() -> None:
    case = valid(contract(policy={"requires_verifier_attestation": False}))
    assert gate(case) == set()
    assert gate({**case, "attestation": None}) == {"attestation_missing"}
    assert gate(with_value(case, ("attestation", "actor", "role"), "operator")) == {"not_verifier"}


@pytest.mark.parametrize("missing", ALL_STATEMENTS)
def test_each_needed_statement_is_required(missing: str) -> None:
    case = valid()
    assert gate(case) == set()
    stated = [name for name in ALL_STATEMENTS if name != missing]
    assert gate(with_value(case, ("attestation", "statements"), stated)) == {"attestation_incomplete"}


@pytest.mark.parametrize(
    "change",
    [
        lambda block: {"none_because": "nobody wrote one"},
        lambda block: {**block, "program_sha256": DIGEST_A},
        lambda block: {**block, "pairs": {**block["pairs"], "mean": 2}},
        lambda block: {**block, "verdicts": {}},
    ],
    ids=["none", "other program", "other pairs", "no verdicts"],
)
def test_the_audit_must_be_about_the_contracts_second_reader(change: Any) -> None:
    case = valid()
    case["audit"] = {**case["audit"], "second_reader": change(case["audit"]["second_reader"])}
    assert gate(case) == {"contract_mismatch"}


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
        "audit": {"missing_units", "blocked_units", "inconclusive_overrun", "claim_coverage_below_minimum"},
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
    # the audit gates need a valid contract, and the packs to count from
    unjudged = (name, "audit") if name in ("contract", "evidence") else (name,)
    others = set().union(*(found for argument, found in codes.items() if argument not in unjudged))
    assert others <= gate({**case, name: None})


def test_audit_from_another_contract_does_not_hide_low_coverage() -> None:
    case = with_value(valid(verdicts=["SAT", "UNAVAILABLE"]), ("audit", "contract_content_sha256"), DIGEST_B)
    assert gate(case) == {"contract_mismatch", "claim_coverage_below_minimum"}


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
        ("audit", "packs", 0, "sha256"),
        ("evidence", 0, 0, "digest"),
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


@pytest.mark.parametrize("name", [*ARGUMENTS[:4], "evidence"])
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


# Every claim is covered on its own: a claim without a decided unit is a gate failure, whatever the other has.


@pytest.mark.parametrize(
    ("mean", "count"),
    [
        pytest.param(["SAT"] * 9, [], id="no-pair-for-count"),
        pytest.param([], ["SAT"] * 9, id="no-pair-for-mean"),
        pytest.param(["SAT"] * 9, ["UNAVAILABLE"], id="unavailable-does-not-count"),
        pytest.param(["SAT"] * 9, ["ERROR"], id="error-does-not-count"),
        pytest.param(["SAT"] * 9, ["SAT", "UNAVAILABLE"], id="count-alone-below-the-minimum"),
    ],
)
def test_one_claim_cannot_make_up_for_the_coverage_of_another(mean: list[str], count: list[str]) -> None:
    assert "claim_coverage_below_minimum" in gate(valid(verdicts=mean, count=count))
    result = can_promote(**valid(verdicts=mean, count=count))
    short = "count" if len(mean) == 9 else "mean"
    assert any(f"minimum coverage 2/3: {short})" in failure["next_action"] for failure in result.failures)


@pytest.mark.parametrize(
    "error",
    [
        ValidationError("synthetic", code="object_corrupt"),
        PreconditionError("synthetic", code="object_missing"),
        PolicyDeniedError("synthetic", code="budget_exceeded"),
    ],
    ids=["corrupt", "missing", "budget"],
)
def test_what_stops_the_reading_of_the_packs_is_raised_and_not_judged(error: BettongError) -> None:
    case = valid()

    class Unreadable:
        def __iter__(self) -> Iterator[list[Any]]:
            raise error

    with pytest.raises(BettongError) as caught:
        can_promote(**{**case, "evidence": Unreadable()})
    assert caught.value is error


@pytest.mark.parametrize(
    ("said", "rows", "code"),
    [
        ({"agreed": 2, "first_decides": 1}, 3, "second_reader_undecided"),
        ({"agreed": 2}, 3, "audit_mismatch"),  # one decision of ours is neither agreed nor ours alone
        ({"second_decides": 1}, 3, "audit_mismatch"),  # there is no pair that we left open
        ({}, 2, "audit_mismatch"),  # three decided units cannot come from two rows
    ],
    ids=["ours alone", "a decision lost", "theirs alone", "too few rows"],
)
def test_the_second_readers_counts_must_fit_the_claims(said: dict[str, int], rows: int, code: str) -> None:
    case = valid()
    block = case["audit"]["second_reader"]
    changed = {**block["verdicts"], "mean": {**block["verdicts"]["mean"], **said}}
    counted = {**block, "verdicts": changed, "rows": dict.fromkeys(block["rows"], rows)}
    case["audit"] = {**case["audit"], "second_reader": counted}
    assert gate(case) == {code}
