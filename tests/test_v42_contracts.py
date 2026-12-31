"""Frozen synthetic expectations for the proposed 4.2 workflow.

The boundary catalogue describes future behavior. These tests check fixture
integrity and independently calculate the numeric examples; they do not
exercise the proposed workflow, which has not been implemented yet.
"""

import hashlib
import itertools
import json
from collections import Counter
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "v42"
FROZEN = {
    "a1.json": "84f8b07f4c2a7a0c9665a3a571ea16f6fdaf3fe20e1316b432f365bf8c5a9577",
    "b2.json": "009b146a072d9da7be9c4fe4b7875fb4f65a8db6d892b2340a0e7dd7f1d63338",
    "boundary_cases.json": "e377ba7fd6a6aee29ca929487d180b7cc4601bf3f2dba7ec70b3335186b2dd20",
    "c1.json": "f49f9af476216019e928e91bd8f474c07723af22de0d9cb7af0b0a57029c35db",
    "oracles.json": "0756839dd94031f02dcfef8a52994e1872ee9add889c43da3af8ddde810edd4c",
}


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(FROZEN))
def test_fixtures_match_frozen_bytes(name: str) -> None:
    assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == FROZEN[name]


def test_joint_answers_are_independently_enumerated() -> None:
    case = load("a1.json")
    groups = case["groups"]
    axes = [range(case["domain"][name][0], case["domain"][name][1] + 1) for name in ("x", "y", "t")]
    background = [
        dict(zip(("x", "y", "t"), point, strict=True))
        for point in itertools.product(*axes)
        if point[0] + point[1] == point[2]
    ]
    actual = {}
    for size in range(len(groups) + 1):
        for selected in itertools.combinations(sorted(groups), size):
            points = [
                point for point in background if all(point[groups[g][0]] == groups[g][1] for g in selected)
            ]
            actual[selected] = points
    assert len(actual) == 8
    selections = [tuple(answer["selection"]) for answer in case["expected"]]
    assert len(selections) == len(set(selections)) == 8
    assert set(selections) == set(actual)
    for answer in case["expected"]:
        selected = tuple(answer["selection"])
        points = actual[selected]
        assert len(points) == answer["count"]
        assert answer["verdict"] == ("SAT" if points else "UNSAT")
        if points:
            witness = dict(zip(case["witness_order"], answer["witness"], strict=True))
            assert witness in points
            # Protocol values are ordered by variable ID, unlike this example.
            wire = [witness[name] for name in sorted(witness)]
            assert dict(zip(sorted(witness), wire, strict=True)) == witness
        else:
            assert answer["witness"] is None
    conflict = tuple(case["conflict"])
    assert not actual[conflict]
    assert all(actual[tuple(g for g in conflict if g != removed)] for removed in conflict)
    assert case["inclusion_minimal"] is True
    for left, points in actual.items():
        for right, other in actual.items():
            if set(left) <= set(right):
                assert all(point in points for point in other)


def test_duplicate_obligation_cannot_hide_missing_obligation() -> None:
    case = load("b2.json")
    expected = Counter(case["inventory"])
    for name in ("control", "duplicate"):
        row = case[name]
        actual = Counter(row["declared"])
        assert sorted((expected - actual).elements()) == row["missing"]
        assert sorted((actual - expected).elements()) == row["extra"]
    assert len(case["inventory"]) == len(case["duplicate"]["declared"])
    guard = case["guard"]
    assert guard["candidate"] in case["inventory"]
    assert guard["original_denominator"] != guard["revised_denominator"]
    assert guard["original_applicable"] is True and guard["revised_applicable"] is False


def test_keyed_and_positional_joins_expose_swap() -> None:
    case = load("c1.json")
    first, second = case["edition_one"], case["edition_two"]
    assert {row["batch"] for row in first} == {row["batch"] for row in second} == {"a", "b"}
    positional = [
        {"batch": left["batch"], "value": right["value"]} for left, right in zip(first, second, strict=True)
    ]
    second_by_key = {row["batch"]: row["value"] for row in second}
    keyed = [{"batch": row["batch"], "value": second_by_key[row["batch"]]} for row in first]
    assert positional == case["operator_positional"]
    assert keyed == case["verifier_keyed"]
    assert positional != keyed
    assert sum(row["value"] for row in positional) == sum(row["value"] for row in keyed) == case["total"]


def test_boundary_catalogue_has_unique_cases_and_controls() -> None:
    catalogue = load("boundary_cases.json")
    assert catalogue["schema"] == "bettong.test-fixture-matrix/1"
    cases = catalogue["cases"]
    identifiers = [case["id"] for case in cases]
    assert len(identifiers) == len(set(identifiers))
    assert len(cases) >= 50
    for case in cases:
        assert case["id"].isidentifier()
        assert case["mutation"]
        assert case["expected"]["state"].isidentifier()
        assert case["control"]["action"]
        assert case["control"]["state"].isidentifier()
        if case["expected"]["code"] is not None:
            assert case["expected"]["code"].isidentifier()
        assert case["control"]["code"] is None


def test_existing_linear_solver_agrees_with_frozen_joint_examples() -> None:
    """The existing solver independently checks each fixed mathematical question."""
    from fractions import Fraction

    from bettong.linear import Equation, Problem, Value, check_answer, solve_problem
    from bettong.solver import Verdict

    case = load("a1.json")
    variables = ("x", "y", "t")
    values = tuple(Value(Fraction(0), Fraction(15), True) for _ in variables)
    balance = Equation("=", ((0, Fraction(1)), (1, Fraction(1)), (2, Fraction(-1))), (), Fraction(0))
    for result in case["expected"]:
        equations = [balance]
        for group in result["selection"]:
            variable, value = case["groups"][group]
            equations.append(Equation("=", ((variables.index(variable), Fraction(1)),), (), Fraction(-value)))
        problem = Problem(values, (), tuple(equations))
        answer = solve_problem(problem, timeout_seconds=30)
        assert answer.verdict == Verdict(result["verdict"])
        assert answer.certificate is not None
        assert check_answer(problem, answer.verdict, answer.certificate)


def test_frozen_query_roster_detects_missing_duplicates_and_cross_readings() -> None:
    case = load("oracles.json")["roster"]

    def identities(rows: list[dict]) -> Counter:
        return Counter((row["reading"], tuple(sorted(row["groups"]))) for row in rows)

    required = identities(case["expected"])
    assert len(required) == sum(required.values()) == 8
    for example in case["cases"]:
        actual = identities(example["actual"])
        assert required - actual == identities(example["missing"])
        assert actual - required == identities(example["extra"])
        assert example["code"] == ("conclusion_roster" if actual != required else None)


def test_frozen_coverage_detects_missing_periods_and_duplicate_occurrences() -> None:
    case = load("oracles.json")["coverage"]

    def identities(rows: list[dict]) -> Counter:
        return Counter((row["parent"], row["period"], row["relation"]) for row in rows)

    inventory = identities(case["inventory"])
    assert len(inventory) == sum(inventory.values()) == 4
    for example in case["cases"]:
        actual = identities(example["actual"])
        assert inventory - actual == identities(example["missing"])
        assert actual - inventory == identities(example["extra"])
        assert example["code"] == ("coverage_mismatch" if actual != inventory else None)


def test_profile_limits_are_inclusive() -> None:
    expected = {
        "max_variables": 64,
        "max_groups": 64,
        "max_readings": 16,
        "max_constraints": 256,
        "max_terms": 4096,
        "max_queries": 64,
        "max_certificate_bytes": 524288,
        "max_request_bytes": 2097152,
        "max_response_bytes": 1048576,
        "max_rational_chars": 1000,
        "max_cases": 1024,
        "max_splits": 4096,
        "max_check_work": 1000000,
        "timeout_ms": 60000,
    }
    limits = load("oracles.json")["limits"]
    assert limits == expected
    examples = load("oracles.json")["limit_cases"]
    assert len(examples) == 2 * len(limits)
    for dimension, ceiling in limits.items():
        cases = [example for example in examples if example["dimension"] == dimension]
        assert {example["used"] for example in cases} == {ceiling, ceiling + 1}
        for example in cases:
            assert example["stage"] == "declared_limit"
            assert example["code"] == ("conclusion_limit" if example["used"] > ceiling else None)
    storage = load("oracles.json")["storage"]
    for example in storage["cases"]:
        assert example["code"] == ("budget_exhausted" if example["used"] > storage["limit"] else None)


def test_reference_persistence_examples() -> None:
    """Check the fixture's small state model, without claiming host enforcement."""
    examples = load("oracles.json")["persistence"]
    for example in examples:
        state = dict(example["before"])
        action = example["action"]
        code = response = None
        if not action["authorized"]:
            code = "host_denied"
        elif action["kind"] == "commit":
            if state["commitment"] is None:
                state["commitment"], state["receipt"] = action["content"], "receipt_1"
                response = state["receipt"]
            elif state["commitment"] == action["content"]:
                response = state["receipt"]
            else:
                code = "commitment_conflict"
        elif action["kind"] == "interrupt_review":
            pass
        elif action["kind"] == "commit_review":
            state["review"], response = "accepted", "review_1"
        elif action["kind"] == "disclose_early":
            state["disclosed"], code = True, "independence_lost"
        else:
            pytest.fail(f"unknown fixture action {action['kind']}")
        assert state == example["after"], example["id"]
        assert code == example["code"], example["id"]
        assert response == example["response"], example["id"]
        if code == "host_denied":
            assert state == example["before"] and response is None


def test_assignment_views_match_before_comparison() -> None:
    for case in load("oracles.json")["assignment_views"]:
        equal = (
            case["operator_assignment"] == case["verifier_assignment"]
            and case["operator_common"] == case["verifier_common"]
        )
        assert case["code"] == (None if equal else "binding_mismatch")
        assert case["state"] == ("comparison_allowed" if equal else "comparison_blocked")


def test_deleted_report_cannot_keep_its_dependent_bound() -> None:
    case = load("oracles.json")["derived_bounds"]
    groups = load("a1.json")["groups"]
    points = [
        {"x": x, "y": y, "t": t}
        for x, y, t in itertools.product(range(16), repeat=3)
        if x + y == t
        and all({"x": x, "y": y, "t": t}[groups[g][0]] == groups[g][1] for g in case["remaining_groups"])
    ]
    assert case["dependent"]["source"] == case["deleted_group"]
    assert len(points) == case["expected"]["remaining_count"]
    assert [points[0][key] for key in ("x", "y", "t")] == case["expected"]["remaining_witness"]
    for bound, count in (
        (case["dependent"], case["expected"]["retained_dependent_count"]),
        (case["repeat"], case["expected"]["independent_repeat_count"]),
    ):
        assert sum(point[bound["variable"]] == bound["value"] for point in points) == count
    assert case["repeat"]["source"] != case["deleted_group"]
    bound = case["unconditional"]
    assert bound["actual_source"] == case["deleted_group"]
    assert bound["required_groups"] == []
    assert sum(point[bound["variable"]] <= bound["maximum"] for point in points) == 0
    assert bound["code"] == "conclusion_binding"
    missing = case["missing_origin"]
    assert missing["required_groups"] is None and missing["code"] == "conclusion_invalid"
    invalid_refutation = case["invalid_refutation"]
    assert invalid_refutation["code"] == "conclusion_evidence_invalid"
    assert invalid_refutation["state"] == "claim_rejected"


def test_cost_accounting_survives_restart_and_distinguishes_roles() -> None:
    case = load("oracles.json")["costs"]
    calls = returned_bytes = 0
    seen = set()
    redundant = []
    for index, event in enumerate(case["events"]):
        calls += event["calls"]
        returned_bytes += event["bytes"]
        if event["kind"] == "restart":
            continue
        key = (event["role"], event["kind"], event["subject"])
        if key in seen:
            redundant.append(index)
        seen.add(key)
    assert calls == case["expected"]["calls"]
    assert returned_bytes == case["expected"]["bytes"]
    assert redundant == case["expected"]["redundant_event_indexes"]


def test_runtime_deadline_distinct_from_declared_limit() -> None:
    for case in load("oracles.json")["runtime_deadline"]:
        overdue = case["elapsed_ms"] > case["timeout_ms"]
        assert case["code"] == ("conclusion_checker_timeout" if overdue else None)
        assert case["state"] == ("no_accepted_response" if overdue else "response_accepted")


def test_unresolved_premise_at_wire_and_upstream_boundaries() -> None:
    for case in load("oracles.json")["premise_verdicts"]:
        if case["context"] == "upstream" and case["verdict"] == "UNKNOWN":
            assert (case["code"], case["state"]) == (None, "conclusion_withheld")
        elif case["context"] == "wire" and case["verdict"] == "UNKNOWN":
            assert (case["code"], case["state"]) == ("conclusion_invalid", "request_rejected")
        else:
            assert (case["code"], case["state"]) == (None, "premise_admitted")


def test_transitive_access_cannot_expose_hidden_roster() -> None:
    case = load("oracles.json")["access_closure"]
    hidden = set(case["hidden"])
    for scenario in case["cases"]:
        visited = set()
        pending = [scenario["requested"]]
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if scenario["follow"]:
                pending.extend(case["references"][current])
        deny = bool(visited & hidden)
        assert scenario["code"] == ("host_denied" if deny else None)
        assert set(scenario["returned"]) == (set() if deny else visited)
