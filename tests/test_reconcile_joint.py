"""Joint search is checked against independent, finite synthetic models."""

import time
from itertools import combinations, product
from random import Random

import pytest

# Functional enumeration isolates the search logic from platform process-limit support.
import bettong.reconcile_joint as joint
from bettong.canonical import seal_record
from bettong.errors import BettongError
from bettong.linear import solve_problem
from bettong.reconcile_joint import compile_problem, required_queries, validate_plan

ISOLATED_WORKER = joint._run_solver


@pytest.fixture(autouse=True)
def local_solver_for_functional_tests(monkeypatch):
    def run_local(model, reading, groups, limits, solver):
        return solve_problem(
            compile_problem(model, reading, groups),
            timeout_seconds=limits["timeout_ms"] / 1000,
            max_cases=limits["max_cases"],
            max_splits=limits["max_splits"],
        )

    monkeypatch.setattr(joint, "_run_solver", run_local)


AUTHORITY = "a" * 64


def origin():
    return {"kind": "independent_domain", "authority": AUTHORITY, "requires": []}


def constraint(identifier, coefficients, constant, requires=(), relation="="):
    return {
        "id": identifier,
        "reading": "r",
        "requires": list(requires),
        "relation": relation,
        "terms": [
            {"variable": name, "coefficient": str(value)} for name, value in sorted(coefficients.items())
        ],
        "constant": str(constant),
        "origin": {"authority": AUTHORITY, "requires": list(requires)},
    }


def plan(groups=("a", "b", "c")):
    variables = [
        {
            "id": name,
            "unit": "widget",
            "low": "0",
            "high": "15",
            "whole": True,
            "low_origin": origin(),
            "high_origin": origin(),
            "whole_origin": origin(),
        }
        for name in ("t", "x", "y")
    ]
    constraints = [
        constraint("background", {"t": -1, "x": 1, "y": 1}, 0),
        constraint("report-a", {"x": 1}, -4, ("a",)),
        constraint("report-b", {"y": 1}, -5, ("b",)),
        constraint("report-c", {"t": 1}, -10, ("c",)),
    ]
    return seal_record(
        {
            "schema": "bettong.joint-plan/1",
            "variables": variables,
            "groups": list(groups),
            "readings": [{"id": "r", "admissible": True}],
            "constraints": constraints,
        }
    )


def claim(kind="pairwise_conflict", groups=("a", "b", "c")):
    return {"kind": kind, "reading": "r", "groups": list(groups), "display": {}}


LIMITS = {
    "max_variables": 64,
    "max_groups": 64,
    "max_readings": 16,
    "max_constraints": 256,
    "max_terms": 4096,
    "max_queries": 64,
    "max_rational_chars": 1000,
    "max_certificate_bytes": 524288,
    "max_check_work": 1000000,
    "max_cases": 1024,
    "max_splits": 4096,
    "timeout_ms": 60000,
    "max_total_ms": 600000,
    "max_query_certificate_bytes": 65536,
    "max_query_check_work": 125000,
    "max_worker_rss_bytes": 2147483648,
}


def authorize(*args):
    return True


def search(model, question, limits, auth, charge, *, solver_check, prior=()):
    return joint.search(
        model,
        question,
        limits,
        lambda *args: auth(*args[:-1]),
        lambda reservation, deadline: charge(reservation),
        solver_check=lambda module, deadline: solver_check(module),
        persist=lambda attempt, deadline: True,
        deadline=time.monotonic() + 120,
        prior=prior,
    )


def run(model, question, limits=None, prior=()):
    charges = []
    attempts = search(
        model,
        question,
        limits or LIMITS,
        authorize,
        lambda reservation: charges.append(reservation) or True,
        prior=prior,
        solver_check=lambda module: True,
    )
    return attempts, charges


def subsets(groups):
    return [subset for count in range(len(groups) + 1) for subset in combinations(groups, count)]


def test_a1_matches_independent_enumeration_and_roster():
    model = plan()
    validate_plan(model, authorize)
    queries = required_queries(model, claim())
    assert set(queries) == {("r", groups) for groups in subsets(("a", "b", "c"))}
    attempts, charges = run(model, claim())
    assert len(charges) == len(queries)
    observed = {tuple(a["groups"]): a["verdict"] for a in attempts}
    assert set(observed) == set(subsets(("a", "b", "c")))
    for selected in observed:
        feasible = any(
            x + y == t
            and ("a" not in selected or x == 4)
            and ("b" not in selected or y == 5)
            and ("c" not in selected or t == 10)
            for t, x, y in product(range(16), repeat=3)
        )
        assert observed[selected] == ("SAT" if feasible else "UNSAT")


def test_ownership_eliminates_copies_but_not_independent_repeat():
    model = plan()
    model["constraints"].append(constraint("report-copy", {"x": 1}, -4, ("a",)))
    model["constraints"].append(constraint("report-repeat", {"x": 1}, -7, ("b",)))
    model["constraints"].sort(key=lambda row: row["id"])
    model = seal_record({k: v for k, v in model.items() if k != "digest"})
    without_a = compile_problem(model, "r", ("b",))
    with_a = compile_problem(model, "r", ("a", "b"))
    # The independent repeat survives deletion; both the observation and its copy disappear.
    assert len(with_a.equations) == len(without_a.equations) + 2
    attempts, _ = run(model, claim("infeasible", ("a", "b")))
    verdicts = {tuple(a["groups"]): a["verdict"] for a in attempts}
    assert verdicts[()] == "SAT"
    assert verdicts[("a", "b")] == "UNSAT"


def test_denied_authority_fails_before_charging():
    charges = []
    with pytest.raises(BettongError) as error:
        search(
            plan(),
            claim(),
            LIMITS,
            lambda *args: False,
            lambda reservation: charges.append(reservation) or True,
            solver_check=lambda module: True,
        )
    assert error.value.code == "conclusion_binding"
    assert charges == []


def test_small_integer_systems_match_enumeration():
    # Fixed cases cover negative coefficients, equality and each inequality direction.
    cases = [
        ((1, 1, -3, "="), (1, -1, 0, "=")),
        ((1, 1, -5, ">="), (1, -1, -2, ">=")),
        ((-1, 1, 1, "<="), (1, 1, -1, "<=")),
        ((1, -1, -3, "="), (1, 1, -1, "=")),
    ]
    rng = Random(42006)
    for _ in range(16):
        rows = [
            tuple(
                (
                    rng.choice((-2, -1, 1, 2)),
                    rng.choice((-2, -1, 1, 2)),
                    rng.randint(-6, 6),
                    rng.choice(("=", "<=", ">=")),
                )
            )
            for _ in range(2)
        ]
        cases.append(tuple(rows))
    for first, second in cases:
        model = plan()
        model["groups"] = ["a", "b"]
        model["variables"] = [v for v in model["variables"] if v["id"] in ("x", "y")]
        for variable in model["variables"]:
            variable["high"] = "3"
        model["constraints"] = [
            constraint("a-rule", {"x": first[0], "y": first[1]}, first[2], ("a",), first[3]),
            constraint("b-rule", {"x": second[0], "y": second[1]}, second[2], ("b",), second[3]),
        ]
        model = seal_record({k: v for k, v in model.items() if k != "digest"})
        attempts, _ = run(model, claim("infeasible", ("a", "b")))
        actual = {tuple(a["groups"]): a["verdict"] for a in attempts}

        def holds(row, x, y):
            value = row[0] * x + row[1] * y + row[2]
            return {"=": value == 0, "<=": value <= 0, ">=": value >= 0}[row[3]]

        expected = any(holds(first, x, y) and holds(second, x, y) for x, y in product(range(4), repeat=2))
        assert actual[("a", "b")] == ("SAT" if expected else "UNSAT")


def test_grouping_changes_conflict_from_three_reports_to_two():
    model = plan()
    model["groups"] = ["ab", "c"]
    for row in model["constraints"]:
        if row["id"] in ("report-a", "report-b"):
            row["requires"] = ["ab"]
            row["origin"]["requires"] = ["ab"]
    model = seal_record({k: v for k, v in model.items() if k != "digest"})
    attempts, _ = run(model, claim("minimal_conflict", ("ab", "c")))
    verdicts = {tuple(a["groups"]): a["verdict"] for a in attempts}
    assert verdicts == {(): "SAT", ("ab",): "SAT", ("c",): "SAT", ("ab", "c"): "UNSAT"}


def test_minimality_roster_requires_each_deletion_witness():
    queries = set(required_queries(plan(), claim("minimal_conflict")))
    assert queries == {
        ("r", ()),
        ("r", ("a", "b", "c")),
        ("r", ("a", "b")),
        ("r", ("a", "c")),
        ("r", ("b", "c")),
    }
    attempts, _ = run(plan(), claim("minimal_conflict"))
    outcomes = {tuple(row["groups"]): row["verdict"] for row in attempts}
    assert outcomes[()] == "SAT"
    assert outcomes[("a", "b", "c")] == "UNSAT"
    assert all(outcomes[groups] == "SAT" for groups in (("a", "b"), ("a", "c"), ("b", "c")))


def test_query_limit_rejects_exhaustive_roster_before_charging():
    charges = []
    limits = {**LIMITS, "max_queries": 7}
    with pytest.raises(BettongError) as error:
        search(
            plan(),
            claim(),
            limits,
            authorize,
            lambda reservation: charges.append(reservation) or True,
            solver_check=lambda module: True,
        )
    assert error.value.code == "conclusion_limit"
    assert charges == []
    attempts, _ = run(plan(), claim(), {**LIMITS, "max_queries": 8})
    assert len(attempts) == 8


def test_inconsistent_background_is_retained_as_a_model_conflict():
    model = plan()
    model["constraints"].append(constraint("impossible-domain", {"x": 1}, -20))
    model["constraints"].sort(key=lambda row: row["id"])
    model = seal_record({k: v for k, v in model.items() if k != "digest"})
    attempts, _ = run(model, claim("infeasible"))
    assert {tuple(row["groups"]): row["verdict"] for row in attempts} == {
        (): "UNSAT",
        ("a", "b", "c"): "UNSAT",
    }


def test_missing_solver_records_unavailable_and_charges_each_attempt(monkeypatch):
    import bettong.reconcile_joint as joint
    from bettong.errors import PreconditionError

    def missing():
        raise PreconditionError("missing", code="solver_missing")

    monkeypatch.setattr(joint, "_z3", missing)
    attempts, charges = run(plan(), claim("minimal_conflict"))
    assert len(attempts) == len(charges) == 5
    assert all(
        row["verdict"] == "UNAVAILABLE" and row["detail"] == "solver_missing" and row["certificate"] is None
        for row in attempts
    )
    assert {row["key"] for row in attempts} == {row["key"] for row in charges}


def test_timeout_preserves_full_conflict_and_resume_reuses_decisive_attempts(monkeypatch):
    import bettong.reconcile_joint as joint
    from bettong.linear import Answer
    from bettong.solver import Verdict

    original = joint._run_solver

    def interrupt_deletions(model, reading, groups, limits, z3):
        if len(groups) == 2:
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return original(model, reading, groups, limits, z3)

    monkeypatch.setattr(joint, "_run_solver", interrupt_deletions)
    first, charges = run(plan(), claim("minimal_conflict"))
    outcomes = {tuple(row["groups"]): row["verdict"] for row in first}
    assert outcomes[("a", "b", "c")] == "UNSAT"
    assert outcomes[()] == "SAT"
    assert all(outcomes[groups] == "TIMEOUT" for groups in (("a", "b"), ("a", "c"), ("b", "c")))
    assert len(charges) == 5
    monkeypatch.setattr(joint, "_run_solver", original)
    resumed, retry_charges = run(plan(), claim("minimal_conflict"), prior=first)
    assert resumed[: len(first)] == first
    assert {tuple(row["groups"]) for row in retry_charges if row["queries"]} == {
        ("a", "b"),
        ("a", "c"),
        ("b", "c"),
    }
    assert all(row["verdict"] == "SAT" for row in resumed[len(first) :])


def test_reservation_rejection_stops_search():
    charges = []

    def reject(reservation):
        charges.append(reservation)
        return False

    with pytest.raises(BettongError) as error:
        search(plan(), claim(), LIMITS, authorize, reject, solver_check=lambda module: True)
    assert error.value.code == "conclusion_limit"
    assert len(charges) == 1
    assert charges[0]["queries"] == 1


def test_premise_check_rejects_missing_pair_duplicate_and_inconsistent_background():
    from bettong.reconcile_joint import check_premises

    model = plan()
    question = claim()
    attempts, _ = run(model, question)

    def check(rows):
        return check_premises(model, question, rows, max_cases=1024, max_splits=4096, max_work=1000000)

    assert check(attempts) is None
    missing = [row for row in attempts if row["groups"] != ["b", "c"]]
    for rows in (missing, missing + [missing[0]]):
        with pytest.raises(BettongError) as error:
            check(rows)
        assert error.value.code == "conclusion_roster"

    inconsistent = plan()
    inconsistent["constraints"].append(constraint("impossible-domain", {"x": 1}, -20))
    inconsistent["constraints"].sort(key=lambda row: row["id"])
    inconsistent = seal_record({k: v for k, v in inconsistent.items() if k != "digest"})
    question = claim("infeasible")
    attempts, _ = run(inconsistent, question)
    with pytest.raises(BettongError) as error:
        check_premises(inconsistent, question, attempts, max_cases=1024, max_splits=4096, max_work=1000000)
    assert error.value.code == "conclusion_evidence_invalid"


def test_timed_out_deletion_cannot_establish_minimality(monkeypatch):
    import bettong.reconcile_joint as joint
    from bettong.linear import Answer
    from bettong.solver import Verdict

    original = joint._run_solver

    def timeout_one(model, reading, groups, limits, z3):
        if len(groups) == 2:
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return original(model, reading, groups, limits, z3)

    monkeypatch.setattr(joint, "_run_solver", timeout_one)
    model, question = plan(), claim("minimal_conflict")
    attempts, _ = run(model, question)
    with pytest.raises(BettongError) as error:
        joint.check_premises(model, question, attempts, max_cases=1024, max_splits=4096, max_work=1000000)
    assert error.value.code == "conclusion_evidence_invalid"


def test_isolated_worker_deadline(monkeypatch):
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(joint, "_WORKER_BOOT", "import time; time.sleep(5)")
    solver = SimpleNamespace(__file__="solver", get_version_string=lambda: "1")
    limits = {**LIMITS, "timeout_ms": 100}
    started = time.monotonic()
    answer = ISOLATED_WORKER(plan(), "r", (), limits, solver)
    assert answer.verdict == "TIMEOUT"
    assert answer.certificate is None
    assert time.monotonic() - started < 3


def test_minimize_preserves_proved_conflict_after_timeout(monkeypatch):
    import bettong.reconcile_joint as joint
    from bettong.linear import Answer
    from bettong.solver import Verdict

    original = joint._run_solver

    def timed(model, reading, groups, limits, solver):
        if len(groups) == 2:
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return original(model, reading, groups, limits, solver)

    monkeypatch.setattr(joint, "_run_solver", timed)
    reservations = []
    result = joint.minimize_conflict(
        plan(),
        "r",
        ["a", "b", "c"],
        LIMITS,
        authorize,
        lambda item, deadline: reservations.append(item) or True,
        solver_check=lambda solver, deadline: True,
        persist=lambda attempt, deadline: True,
        deadline=time.monotonic() + 120,
    )
    assert result["conflict"] == ["a", "b", "c"]
    assert result["complete"] is False
    assert result["probes"][0]["removed"] == "a"
    assert result["probes"][0]["verdict"] == "TIMEOUT"
    assert any(a["groups"] == ["a", "b", "c"] and a["verdict"] == "UNSAT" for a in result["attempts"])
    assert len([r for r in reservations if r["queries"]]) == 3


def test_real_isolated_worker_solves_and_records_sampled_rss():
    from bettong.solver import _z3

    solver, _ = _z3()
    answer = ISOLATED_WORKER(plan(), "r", (), LIMITS, solver)
    assert answer.verdict == "SAT", answer.detail
    assert answer.sampled_peak_rss_bytes > 0
    assert answer.certificate is not None


def test_worker_withholds_on_memory_sample_failure_and_overrun(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(joint, "_WORKER_BOOT", "import time; time.sleep(5)")
    solver = SimpleNamespace(__file__="solver", get_version_string=lambda: "1")
    limits = {**LIMITS, "timeout_ms": 1000}

    def unavailable(pid):
        raise OSError("unavailable")

    monkeypatch.setattr(joint, "_sample_rss", unavailable)
    answer = ISOLATED_WORKER(plan(), "r", (), limits, solver)
    assert answer.verdict == "ERROR" and answer.detail == "rss_measurement_failed"
    monkeypatch.setattr(joint, "_sample_rss", lambda pid: limits["max_worker_rss_bytes"] + 1)
    answer = ISOLATED_WORKER(plan(), "r", (), limits, solver)
    assert answer.verdict == "UNKNOWN" and answer.detail == "rss_limit"
    assert answer.sampled_peak_rss_bytes > limits["max_worker_rss_bytes"]


def short_numbers_plan():
    model = plan()
    model["constraints"][-1]["constant"] = "-9"
    return seal_record({k: v for k, v in model.items() if k != "digest"})


def test_background_is_searched_before_observations():
    attempts, charges = run(plan(), claim("infeasible"))
    assert charges[0]["groups"] == []
    assert attempts[0]["groups"] == []


def test_display_rational_limit_checked_before_reservation():
    model = short_numbers_plan()
    question = {
        "kind": "feasible",
        "reading": "r",
        "groups": ["a"],
        "display": {"witness": ["1/2", "4", "0"]},
    }
    charges = []
    with pytest.raises(BettongError) as error:
        search(
            model,
            question,
            {**LIMITS, "max_rational_chars": 2},
            authorize,
            lambda row: charges.append(row) or True,
            solver_check=lambda module: True,
        )
    assert error.value.code == "conclusion_limit"
    assert not charges


def test_generated_rational_limit_withholds_certificate(monkeypatch):
    from bettong.linear import Answer
    from bettong.solver import Verdict

    monkeypatch.setattr(
        joint, "_run_solver", lambda *args: Answer(Verdict.SAT, {"point": ["1/2", "4", "0"]}, "")
    )
    attempts, _ = run(short_numbers_plan(), claim("infeasible"), {**LIMITS, "max_rational_chars": 2})
    assert all(
        a["verdict"] == "UNKNOWN" and a["certificate"] is None and a["detail"] == "resource_limit"
        for a in attempts
    )


def test_one_unit_checker_work_withholds_instead_of_claiming_bad_certificate():
    limits = {**LIMITS, "max_query_check_work": 1}
    attempts, _ = run(plan(), claim("infeasible"), limits)
    assert all(
        a["verdict"] == "UNKNOWN" and a["certificate"] is None and a["detail"] == "resource_limit"
        for a in attempts
    )


def test_reused_certificate_respects_byte_cap():
    model, question = plan(), claim("infeasible")
    prior, _ = run(model, question)
    with pytest.raises(BettongError) as error:
        run(model, question, {**LIMITS, "max_query_certificate_bytes": 1}, prior=prior)
    assert error.value.code == "conclusion_limit"


def test_prior_certificate_is_rechecked_against_the_original_question():
    from copy import deepcopy

    model, question = plan(), claim("infeasible")
    prior, _ = run(model, question)
    corrupted = deepcopy(prior)
    background = next(row for row in corrupted if row["groups"] == [])
    background["certificate"]["point"] = ["99", "99", "99"]
    with pytest.raises(BettongError) as error:
        run(model, question, prior=corrupted)
    assert error.value.code == "conclusion_evidence_invalid"


def test_persisted_first_attempt_survives_later_denied_reservation():
    saved, reservations, deadlines = [], [], []
    deadline = time.monotonic() + 120

    def charge(row, bound):
        deadlines.append(bound)
        reservations.append(row)
        return len(reservations) == 1

    def persist(row, bound):
        deadlines.append(bound)
        saved.append(row)
        return True

    with pytest.raises(BettongError) as error:
        joint.search(
            plan(),
            claim("infeasible"),
            LIMITS,
            authorize,
            charge,
            solver_check=lambda solver, bound: True,
            persist=persist,
            deadline=deadline,
        )
    assert error.value.code == "conclusion_limit"
    assert len(saved) == 1 and saved[0]["groups"] == [] and saved[0]["verdict"] == "SAT"
    assert len(reservations) == 2
    assert all(0 < bound <= deadline for bound in deadlines)


def test_prior_recheck_is_charged_before_reuse():
    model, question = plan(), claim("infeasible")
    prior, _ = run(model, question)
    reservations = []
    result = joint.search(
        model,
        question,
        LIMITS,
        authorize,
        lambda row, bound: reservations.append(row) or True,
        solver_check=lambda solver, bound: True,
        persist=lambda row, bound: True,
        deadline=time.monotonic() + 120,
        prior=prior,
    )
    assert result == prior
    assert len(reservations) == 2
    assert all(row["queries"] == 0 and row["check_work"] > 0 for row in reservations)
    assert {row["key"] for row in reservations} == {row["key"] for row in prior}


def test_expired_deadline_refuses_before_callbacks():
    called = []
    with pytest.raises(BettongError) as error:
        joint.search(
            plan(),
            claim("infeasible"),
            LIMITS,
            lambda *args: called.append("auth") or True,
            lambda *args: called.append("charge") or True,
            solver_check=lambda *args: called.append("solver") or True,
            persist=lambda *args: called.append("persist") or True,
            deadline=time.monotonic() - 1,
        )
    assert error.value.code == "conclusion_limit"
    assert called == []


def test_denied_recheck_charge_prevents_reuse():
    model, question = plan(), claim("infeasible")
    prior, _ = run(model, question)
    charges, saved = [], []
    with pytest.raises(BettongError) as error:
        joint.search(
            model,
            question,
            LIMITS,
            authorize,
            lambda row, bound: charges.append(row) or False,
            solver_check=lambda solver, bound: True,
            persist=lambda row, bound: saved.append(row) or True,
            deadline=time.monotonic() + 120,
            prior=prior,
        )
    assert error.value.code == "conclusion_limit"
    assert len(charges) == 1 and charges[0]["queries"] == 0
    assert saved == []


def test_failed_persistence_stops_before_next_reservation():
    charges = []
    with pytest.raises(BettongError):
        joint.search(
            plan(),
            claim("infeasible"),
            LIMITS,
            authorize,
            lambda row, bound: charges.append(row) or True,
            solver_check=lambda solver, bound: True,
            persist=lambda row, bound: False,
            deadline=time.monotonic() + 120,
        )
    assert len(charges) == 1
    assert charges[0]["groups"] == []


@pytest.mark.parametrize(
    "changes",
    [
        {"max_query_check_work": 200000, "max_check_work": 1000000},
        {"timeout_ms": 60000, "max_total_ms": 300000},
    ],
)
def test_minimize_preflights_background_rechecks(changes):
    charges = []
    with pytest.raises(BettongError) as error:
        joint.minimize_conflict(
            plan(),
            "r",
            ["a", "b", "c"],
            {**LIMITS, **changes},
            lambda *args: True,
            lambda reservation, deadline: charges.append(reservation) or True,
            solver_check=lambda solver, deadline: True,
            persist=lambda attempt, deadline: True,
            deadline=time.monotonic() + 120,
        )
    assert error.value.code == "conclusion_limit"
    assert charges == []
