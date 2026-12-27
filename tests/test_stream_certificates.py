"""Exercise bounded stream certificates and the actual development Lean checker."""

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

import bettong.stream_lean as stream_lean
from bettong.engine import Engine
from bettong.errors import PreconditionError, ValidationError
from bettong.leanbridge import check_lines
from bettong.stream_certificates import questions
from bettong.stream_reference import reference

CHECKER = Path(__file__).resolve().parents[1] / "lean" / ".lake" / "build" / "bin" / "bettong-check"


def rows(values=None):
    values = values or ["1.0"] * 24
    return tuple((f"{i:02}", value, "V") for i, value in enumerate(values))


@pytest.fixture
def checker():
    if not CHECKER.is_file():
        if os.environ.get("BETTONG_LEAN_REQUIRED") == "1":
            pytest.fail("Lean checker is required but not built")
        pytest.skip("the Lean checker is not built; run make lean")
    return CHECKER


@pytest.mark.parametrize("claim", ["daily-max", "daily-mean"])
@pytest.mark.parametrize(
    "published,verdicts",
    [
        ("1.0", ["SAT"]),
        ("1.2", ["UNSAT", "SAT"]),
        ("1.3", ["UNSAT", "UNSAT"]),
        ("0.8", ["UNSAT", "SAT"]),
        ("0.7", ["UNSAT", "UNSAT"]),
    ],
)
def test_certificates_checked_by_lean(checker, claim, published, verdicts):
    hourly = rows()
    pair = reference("widget/day", published, published, hourly)
    lines = questions("widget/day", published, published, hourly, claim, pair[claim == "daily-mean"])
    assert [json.loads(q)["verdict"] for q in lines] == verdicts
    assert check_lines([str(checker)], 120, list(lines)) == [True] * len(lines)


def test_max_plateau_and_mixed_selected_values(checker):
    hourly = rows(["2.0", "2.0", *(["1.0"] * 22)])
    pair = reference("widget/day", "1.1", "1.7", hourly)
    lines = questions("widget/day", "1.1", "1.7", hourly, "daily-max", pair[0])
    assert [json.loads(q)["verdict"] for q in lines] == ["UNSAT", "UNSAT"]
    assert check_lines([str(checker)], 120, list(lines)) == [True, True]


@pytest.mark.parametrize(
    "damage", ["wrong_claim", "wrong_decision", "nonbytes", "short", "duplicate", "out_of_order", "list"]
)
def test_questions_reject_bad_bindings_and_hourly_shapes(damage):
    hourly = rows()
    pair = reference("widget/day", "1.0", "1.0", hourly)
    claim, expected = "daily-max", pair[0]
    if damage == "wrong_claim":
        claim = "daily-median"
    elif damage == "wrong_decision":
        expected = pair[1]
    elif damage == "nonbytes":
        expected = pair[0].decode()
    elif damage == "short":
        hourly = hourly[:-1]
    elif damage == "duplicate":
        hourly = (hourly[0], hourly[0], *hourly[2:])
    elif damage == "out_of_order":
        hourly = (hourly[1], hourly[0], *hourly[2:])
    else:
        hourly = list(hourly)
    with pytest.raises(ValueError):
        questions("widget/day", "1.0", "1.0", hourly, claim, expected)


def test_unknown_is_not_certified():
    hourly = tuple((h, v, "X") for h, v, _ in rows())
    pair = reference("widget/day", "1.0", "1.0", hourly)
    with pytest.raises(ValueError):
        questions("widget/day", "1.0", "1.0", hourly, "daily-max", pair[0])


def test_certificate_checks_flush_and_receipt_actual_checker(checker, monkeypatch):
    with checker.open("rb") as source:
        sha = hashlib.file_digest(source, "sha256").hexdigest()
    monkeypatch.setattr(stream_lean, "installed_proof", lambda engine: {"checker": sha})
    checks = stream_lean.CertificateChecks(
        Engine(checker.with_name("bettong-engine"), "test", "a" * 64), time.monotonic() + 120
    )
    hourly = rows()
    pair = reference("widget/day", "1.0", "1.2", hourly)
    assert checks.allocate(*pair) == (0,)
    checks.submit("widget/day", "1.0", "1.2", hourly, pair, (0,))
    sat = reference("widget/next", "1.0", "1.0", hourly)
    assert checks.allocate(*sat) == (0, 1)
    checks.submit("widget/next", "1.0", "1.0", hourly, sat, (0, 1))
    receipt = checks.receipt()
    assert receipt["checked"] == 4
    assert receipt["by_claim"]["daily-max"] == {
        "contradictions": 1,
        "attempted": 3,
        "completed": 3,
        "excluded": 0,
    }
    assert receipt["by_claim"]["daily-mean"] == {
        "contradictions": 0,
        "attempted": 1,
        "completed": 1,
        "excluded": 0,
    }


def test_missing_checker_refuses_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_lean, "installed_proof", lambda engine: {"checker": "a" * 64})
    checks = stream_lean.CertificateChecks(
        Engine(tmp_path / "bettong-engine", "test", "b" * 64), time.monotonic() + 120
    )
    hourly = rows()
    pair = reference("widget/day", "1.0", "1.0", hourly)
    checks.submit("widget/day", "1.0", "1.0", hourly, pair, checks.allocate(*pair))
    with pytest.raises(PreconditionError) as error:
        checks.receipt()
    assert error.value.code == "redecider_missing"
    assert checks.completed == [0, 0]


def test_allocation_limits_and_expired_deadline(checker, monkeypatch):
    monkeypatch.setattr(stream_lean, "installed_proof", lambda engine: {"checker": "a" * 64})
    checks = stream_lean.CertificateChecks(
        Engine(checker.with_name("bettong-engine"), "test", "b" * 64), time.monotonic() - 1
    )
    hourly = rows()
    pair = reference("widget/day", "1.0", "1.2", hourly)
    checks.contradictions = [10000, 0]
    assert checks.allocate(*pair) == ()
    checks.other = 10000
    assert checks.allocate(*reference("widget/day", "1.0", "1.0", hourly)) == ()
    with pytest.raises(ValidationError):
        checks.submit("widget/day", "1.0", "1.2", hourly, pair, (0,))


@pytest.mark.parametrize(
    ("selected", "published"),
    [
        (["1.0"], "1.2"),
        (["-1.0"], "-1.3"),
        (["-3.0", "-1.0", "-1.0"], "-1.2"),
        (["1.0", "2.0", "2.0"], "1.7"),
        (["1.0", "2.0", "3.0"], "3.2"),
        (["-2.0", "0.0", "2.0"], "4.0"),
    ],
)
def test_direct_max_refutations_match_legacy_and_reference(selected, published):
    from fractions import Fraction

    from bettong.canonical import canonical_json_bytes
    from bettong.linear import Equation, Extreme, Problem, Value, _from_bounds, _system, check_answer
    from bettong.stream_reference import _number

    hourly = tuple(
        (f"{i:02}", selected[i] if i < len(selected) else "-999", "V" if i < len(selected) else "M")
        for i in range(24)
    )
    original = reference("widget/day", "0.0", published, hourly)[0]
    lines = questions("widget/day", "0.0", published, hourly, "daily-max", original)
    assert reference("widget/day", "0.0", published, hourly)[0] == original
    assert original.split(b"\t")[2] == b"UNSAT"
    assert len(lines) == 2
    centres = [Fraction(_number(value), 20) for value in selected]
    p = Fraction(_number(published), 20)
    n = len(centres)
    for radius, line in enumerate(lines, start=1):
        payload = json.loads(line)
        assert line == canonical_json_bytes(payload)
        r = Fraction(radius, 20)
        values = tuple(Value(x - r, x + r, False) for x in (*centres, p))
        problem = Problem(
            values,
            (Extreme("max", tuple(range(n))),),
            (Equation("=", ((n, Fraction(-1)),), ((0, Fraction(1)),), Fraction(0)),),
        )
        assert check_answer(problem, payload["verdict"], payload["certificate"])
        if payload["verdict"] == "SAT":
            assert radius == 2
            continue
        legacy_cases = []
        for choice in range(n):
            system = _system(problem, (choice,))
            combination = _from_bounds(system.rows)
            if combination is None:
                member = max(range(n), key=lambda i: centres[i])

                def row_index(coefficients, bound, rows=system.rows):
                    return next(
                        i
                        for i, row in enumerate(rows)
                        if row.coefficients == coefficients and row.bound == bound
                    )

                one = Fraction(1)
                indices = [
                    row_index(((member, -one),), -(centres[member] - r)),
                    row_index(((n, one),), p + r),
                    row_index(tuple(sorted(((choice, one), (n, -one)))), Fraction()),
                ]
                if member != choice:
                    indices.append(row_index(tuple(sorted(((member, one), (choice, -one)))), Fraction()))
                combination = [(i, one) for i in sorted(indices)]
            legacy_cases.append({"combine": [[i, str(value)] for i, value in combination]})
        assert check_answer(problem, "UNSAT", {"cases": legacy_cases})
        assert len(payload["certificate"]["cases"]) == len(legacy_cases) == n


@pytest.mark.parametrize("budget", [1, 2])
def test_charge_every_question_before_execution_and_preserve_on_interrupt(tmp_path, monkeypatch, budget):
    from dataclasses import replace
    from functools import partial

    from lab import Lab

    from bettong.errors import PolicyDeniedError
    from bettong.ledger import RunState
    from bettong.pipeline import _charge_solver

    monkeypatch.setattr(stream_lean, "installed_proof", lambda engine: {"checker": "a" * 64})
    monkeypatch.setattr(stream_lean, "check_program", lambda *args: None)
    launched = []
    with Lab(tmp_path).open() as run:
        run.policy = replace(run.policy, max_solver_calls=budget)
        checks = stream_lean.CertificateChecks(
            Engine(tmp_path / "bettong-engine", "test", "b" * 64),
            time.monotonic() + 30,
            charge=partial(_charge_solver, run),
        )

        def interrupt(command, timeout, lines):
            launched.append(len(lines))
            assert RunState.load(run.state_path).counters["solver_calls"] == len(lines) == 2
            raise KeyboardInterrupt

        monkeypatch.setattr(stream_lean, "check_lines", interrupt)
        hourly = rows()
        pair = reference("widget/day", "1.0", "1.2", hourly)
        checks.submit("widget/day", "1.0", "1.2", hourly, pair, checks.allocate(*pair))
        with pytest.raises(PolicyDeniedError if budget == 1 else KeyboardInterrupt):
            checks.receipt()
        assert launched == ([] if budget == 1 else [2])
        assert run.usage.solver_calls == sum(launched)
        assert checks.completed == [0, 0]
