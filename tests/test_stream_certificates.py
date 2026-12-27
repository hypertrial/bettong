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
