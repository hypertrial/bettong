"""The builders and stubs that labs use in their own offline tests: they are valid, truthful and pytest-free."""

import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from bettong import solver, testing
from bettong.contracts import validate_contract
from bettong.errors import BlockedError, ValidationError
from bettong.evidence import build_evidence, replay_evidence
from bettong.exact import parse_rational
from bettong.fetch import fetch_url
from bettong.ledger import Actor
from bettong.policy import Policy
from bettong.schemas import validate_instance
from bettong.solver import FakeSolver, Verdict, run_solver
from bettong.store import Store

URL = "https://widgets.example/readings"
CASES = {
    "SAT": testing.FEASIBLE,
    "UNSAT": testing.INFEASIBLE,
    "UNAVAILABLE": testing.EMPTY,
}


def test_contracts_are_valid() -> None:
    contracts = [
        testing.exploratory_contract(),
        testing.frozen_contract(),
        testing.frozen_contract(mode="prospective", version=2),
    ]
    for contract in contracts:
        validate_instance("contract", contract)
        validate_contract(contract)
    assert [contract["mode"] for contract in contracts] == ["exploratory", "frozen", "prospective"]
    assert ["content_sha256" in contract for contract in contracts] == [False, True, True]
    assert contracts[1]["content_sha256"] != contracts[2]["content_sha256"]


@pytest.mark.parametrize("build", [testing.exploratory_contract, testing.frozen_contract])
def test_contracts_are_fresh(build: Any) -> None:
    extensions = {"x_note": ["kept"]}
    first = build(extensions=extensions)
    first["claims"].clear()
    first["extensions"]["x_note"].clear()
    assert extensions == {"x_note": ["kept"]}
    validate_contract(build(extensions=extensions))


def test_observations_follow_the_reader_format() -> None:
    rows = testing.observations("-5/2", ["2.50", "3"], unit_ref="widget-9", source_sha256="b" * 64)
    assert [row["kind"] for row in rows] == ["reported", "record", "record"]
    assert len({row["ref"] for row in rows}) == 3
    for row in rows:
        assert set(row) == {"unit_ref", "kind", "source_sha256", "ref", "values"}
        assert (row["unit_ref"], row["source_sha256"]) == ("widget-9", "b" * 64)
    values = [value for row in rows for value in row["values"].values()]
    assert [(value["raw"], value["value"], value["status"]) for value in values] == [
        ("-5/2", "-5/2", "ok"),
        ("2.50", "5/2", "ok"),
        ("3", "3", "ok"),
    ]


def test_a_missing_value_is_never_zero() -> None:
    (row,) = testing.observations(*testing.EMPTY)
    (value,) = row["values"].values()
    assert (row["kind"], value["raw"], value["value"], value["status"]) == ("reported", None, None, "missing")
    assert value["reason"]
    result = testing.claim_result(*testing.EMPTY)
    assert (result["reported"], result["recomputed"]) == ({"mean": None}, {"mean": None})


@pytest.mark.parametrize("build", [testing.observations, testing.claim_result])
def test_builders_refuse_inexact_text(build: Any) -> None:
    for case in (("1e3", ["1"]), ("1", ["1e3"])):
        with pytest.raises(ValidationError) as caught:
            build(*case)
        assert caught.value.code == "invalid_rational"


@pytest.mark.parametrize("verdict", CASES)
def test_cases_give_their_verdict_through_evidence_and_replay(verdict: str) -> None:
    published, readings = CASES[verdict]
    claim = testing.claim_result(published, readings)
    record = build_evidence(
        contract=testing.frozen_contract(),
        claim=claim,
        source={"id": "readings", "url": URL, "sha256": "a" * 64, "ref": "row 1"},
        subject={"ref": claim["unit_ref"], "grain": {}},
        actor=Actor("operator", "agent-operator", "session-operator-1"),
        git_revision="synthetic",
    )
    validate_instance("evidence", record)
    assert record["verdict"] == verdict
    replayed = replay_evidence(record, solver=run_solver)
    assert replayed.verdict == Verdict(verdict)
    assert replayed.status == ("inconclusive" if verdict == "UNAVAILABLE" else "verified")


@pytest.mark.parametrize(
    ("published", "readings", "verdict"),
    [
        ("0.3", ["0.1", "0.5"], "SAT"),
        ("-1/3", ["-1", "0", "0"], "SAT"),
        ("0.3333333333333333", ["1", "0", "0"], "UNSAT"),
        ("0", ["0"], "SAT"),
        ("1", [], "UNAVAILABLE"),
        (None, ["1"], "UNAVAILABLE"),
    ],
)
def test_claims_are_exact_and_agree_with_z3(published: str | None, readings: list[str], verdict: str) -> None:
    claim = testing.claim_result(published, readings)
    assert claim["verdict"] == verdict
    if readings:
        mean = sum(map(Fraction, readings), Fraction()) / len(readings)
        assert parse_rational(str(claim["recomputed"]["mean"])) == mean
    if verdict != "UNAVAILABLE":
        assert run_solver(claim["derivation"]["payload"], 10).verdict == Verdict(verdict)


def test_stub_transport_serves_fetch_url_in_order(tmp_path: Path) -> None:
    policy = Policy.from_contract(testing.frozen_contract())
    transport = testing.StubTransport(testing.StubResponse(b"1,3\n"), OSError("no route"))
    with Store(tmp_path.resolve() / "store") as store:
        fetched = fetch_url(URL, policy, store, transport=transport)
        assert store.raw_path(fetched.sha256).read_bytes() == b"1,3\n"
        for _ in range(2):  # the scripted failure, then a call past the end of the script
            with pytest.raises(BlockedError) as caught:
                fetch_url(URL, policy, store, transport=transport)
            assert caught.value.code == "fetch_failed"
    assert [request.url for request in transport.requests] == [URL] * 3


def test_stub_response_length_header() -> None:
    assert testing.StubResponse(b"abc").headers == {"Content-Length": "3"}
    for headers in ({"content-length": "9"}, {"Transfer-Encoding": "chunked"}):
        assert testing.StubResponse(b"abc", headers=headers).headers == headers
    response = testing.StubResponse(b"abc", status=404)
    assert (response.status, response.read(2), response.read(2), response.read(2)) == (404, b"ab", b"c", b"")


def test_module_needs_neither_pytest_nor_z3() -> None:
    assert testing.FakeSolver is solver.FakeSolver
    script = """
import sys
sys.modules["pytest"] = sys.modules["z3"] = None
from bettong import testing
testing.frozen_contract()
print(testing.claim_result(*testing.INFEASIBLE)["verdict"])
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "UNSAT\n", "")


# run_synthetic: the lab's checker sees each case once, and the solver is asked only about decisive verdicts.


class _Recording:
    """A correct checker that records, for each case, how many readings it got and the kind of the reported one."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def check(
        self,
        claim_id: str,
        observations: list[dict[str, Any]],
        reported: dict[str, Any],
        contract: dict[str, Any],
    ) -> Any:
        self.calls.append((len(observations), reported["kind"]))
        readings = [item["values"]["reading"]["value"] for item in observations]
        values = [value for value in readings if value is not None]
        return testing.claim_result(
            reported["values"]["mean"]["value"], values, unit_ref=reported["unit_ref"]
        )


def test_run_synthetic_gives_the_expected_verdicts_with_the_real_solver() -> None:
    assert testing.run_synthetic(_Recording()) == testing.SYNTHETIC_EXPECTED


def test_the_checker_gets_each_case_as_its_readings_and_its_reported_value() -> None:
    checker = _Recording()
    testing.run_synthetic(checker, FakeSolver([Verdict.SAT, Verdict.UNSAT]))
    assert checker.calls == [(2, "reported"), (1, "reported"), (0, "reported")]


def test_the_solver_is_asked_only_about_decisive_verdicts_and_with_the_contract_timeout() -> None:
    solver = FakeSolver([Verdict.SAT, Verdict.UNSAT])
    assert testing.run_synthetic(_Recording(), solver) == testing.SYNTHETIC_EXPECTED
    assert len(solver.calls) == 2
    assert all("assert" in smtlib for smtlib, _ in solver.calls)
    assert [timeout for _, timeout in solver.calls] == [10, 10]


def test_a_solver_that_says_nothing_turns_a_decisive_verdict_into_error() -> None:
    expected = {"feasible": "ERROR", "infeasible": "ERROR", "empty": "UNAVAILABLE"}
    assert testing.run_synthetic(_Recording(), FakeSolver([])) == expected


@pytest.mark.parametrize(
    ("script", "case"),
    [
        pytest.param([Verdict.UNSAT, Verdict.UNSAT], "feasible", id="solver-contradicts-feasible"),
        pytest.param([Verdict.SAT, Verdict.SAT], "infeasible", id="solver-contradicts-infeasible"),
    ],
)
def test_a_solver_that_contradicts_a_decisive_verdict_is_refused_as_verdict_mismatch(
    script: list[Verdict], case: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        testing.run_synthetic(_Recording(), FakeSolver(script))
    assert caught.value.code == "verdict_mismatch"


class _Lean:
    """A correct checker whose derivation is of the given kind, so the solver cannot decide it."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def check(
        self,
        claim_id: str,
        observations: list[dict[str, Any]],
        reported: dict[str, Any],
        contract: dict[str, Any],
    ) -> Any:
        readings = [item["values"]["reading"]["value"] for item in observations]
        claim = testing.claim_result(
            reported["values"]["mean"]["value"],
            [value for value in readings if value is not None],
            unit_ref=reported["unit_ref"],
        )
        return {**claim, "derivation": {"kind": self.kind, "payload": f"({self.kind} payload)"}}


@pytest.mark.parametrize("kind", ["lean-input", "exact"])
def test_a_replay_adapter_that_agrees_verifies_each_case_through_replay_evidence(kind: str) -> None:
    seen: list[dict[str, Any]] = []

    def replay(record: dict[str, Any]) -> Verdict:
        seen.append(record)
        return Verdict(record["verdict"])

    assert testing.run_synthetic(_Lean(kind), FakeSolver([]), replay=replay) == testing.SYNTHETIC_EXPECTED
    assert {record["derivation"]["kind"] for record in seen} == {kind}
    assert len(seen) == 2  # the two decisive cases; the empty case is not decisive, so it is not replayed


@pytest.mark.parametrize("kind", ["lean-input", "exact"])
def test_a_decisive_case_without_a_replay_adapter_is_error_not_the_expected_verdict(kind: str) -> None:
    expected = {"feasible": "ERROR", "infeasible": "ERROR", "empty": "UNAVAILABLE"}
    assert testing.run_synthetic(_Lean(kind), FakeSolver([])) == expected


def test_a_replay_adapter_that_contradicts_the_record_is_refused_as_verdict_mismatch() -> None:
    def contrary(record: dict[str, Any]) -> Verdict:
        return Verdict.UNSAT if record["verdict"] == "SAT" else Verdict.SAT

    with pytest.raises(ValidationError) as caught:
        testing.run_synthetic(_Lean("lean-input"), FakeSolver([]), replay=contrary)
    assert caught.value.code == "verdict_mismatch"


@pytest.mark.parametrize(
    "replay",
    [
        pytest.param(lambda record: Verdict.UNKNOWN, id="unknown"),
        pytest.param(lambda record: Verdict.ERROR, id="error"),
        pytest.param(lambda record: 1 / 0, id="raises"),
    ],
)
def test_a_replay_adapter_that_decides_nothing_gives_error_for_a_decisive_case(replay: Any) -> None:
    expected = {"feasible": "ERROR", "infeasible": "ERROR", "empty": "UNAVAILABLE"}
    assert testing.run_synthetic(_Lean("lean-input"), FakeSolver([]), replay=replay) == expected


def test_own_cases_of_another_claim_run_under_their_own_names_and_contract() -> None:
    """A lab's cases: any name, any contract, and the checker gets the case's own contract."""
    rows = testing.observations("7/2", ("3", "4"))
    contract = testing.exploratory_contract(question="another question")
    seen: list[str] = []

    class Named(_Recording):
        def check(self, claim_id: str, observations: Any, reported: Any, received: dict[str, Any]) -> Any:
            seen.append(received["question"])
            return super().check(claim_id, observations, reported, received)

    cases = {"other-claim": testing.SyntheticCase(contract, rows[0], rows[1:], "mean")}
    assert testing.run_synthetic(Named(), FakeSolver([Verdict.SAT]), cases=cases) == {"other-claim": "SAT"}
    assert seen == ["another question"]


def test_a_checker_error_passes_through_unchanged() -> None:
    error = BlockedError("the checker is not written yet", code="domain_adapter_missing")

    class Blocked:
        def check(self, claim_id: str, observations: Any, reported: Any, contract: Any) -> Any:
            raise error

    with pytest.raises(BlockedError) as caught:
        testing.run_synthetic(Blocked())
    assert caught.value is error


def test_a_malformed_claim_is_refused_by_build_evidence() -> None:
    class Partial:
        def check(self, claim_id: str, observations: Any, reported: Any, contract: Any) -> Any:
            claim = testing.claim_result(reported["values"]["mean"]["value"], [])
            del claim["derivation"]
            return claim

    with pytest.raises(ValidationError) as caught:
        testing.run_synthetic(Partial())
    assert caught.value.code == "claim_invalid"


@pytest.mark.parametrize("changed", [{"claim_id": "other"}, {"unit_ref": "widget-9"}], ids=["claim", "unit"])
def test_a_result_of_another_claim_or_unit_is_refused(changed: dict[str, str]) -> None:
    class Elsewhere(_Recording):
        def check(self, *args: Any) -> Any:
            return {**super().check(*args), **changed}

    with pytest.raises(ValidationError) as caught:
        testing.run_synthetic(Elsewhere(), FakeSolver([]))
    assert caught.value.code == "claim_invalid"


def test_a_checker_that_edits_its_contract_cannot_change_the_next_case() -> None:
    class Clearing(_Recording):
        def check(self, claim_id: str, observations: Any, reported: Any, contract: dict[str, Any]) -> Any:
            self.calls.append((len(contract["claims"]), reported["kind"]))
            contract["claims"].clear()
            return testing.claim_result(reported["values"]["mean"]["value"], [])

    checker = Clearing()
    testing.run_synthetic(checker, FakeSolver([]))
    assert [claims for claims, _ in checker.calls] == [1, 1, 1]
