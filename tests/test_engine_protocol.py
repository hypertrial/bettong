"""Adversarial subprocess checks of the normalized exact engine protocol."""

import hashlib
import itertools
import json
import random
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLAN = "a" * 64


@pytest.fixture(scope="session")
def engine() -> Path:
    target = ROOT / "build" / "rust"
    subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--offline",
            "--release",
            "--manifest-path",
            str(ROOT / "engine" / "Cargo.toml"),
            "--target-dir",
            str(target),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return target / "release" / "bettong-engine"


def problem(
    values: list, extremes: list, relation: str, direct: list, ext: list, constant: str = "0"
) -> dict:
    return {"values": values, "extremes": extremes, "equations": [[relation, direct, ext, constant]]}


def invoke(
    engine: Path, tmp_path: Path, payload: Any, *, raw: bool = False
) -> tuple[subprocess.CompletedProcess, Path]:
    source, output = tmp_path / "request.json", tmp_path / "reply.json"
    source.write_bytes(payload if raw else json.dumps(payload).encode())
    return subprocess.run([str(engine), str(source), str(output)], capture_output=True, text=True), output


def request(problems: list) -> dict:
    return {"schema": "bettong.engine/1", "operation": "evaluate", "plan": PLAN, "problems": problems}


def oracle(p: dict) -> dict:
    """Enumerate interval corners, evaluating each physical variable once."""
    relation, direct, extrema_terms, constant = p["equations"][0]
    candidates = []
    for values in itertools.product(*[(Fraction(lo), Fraction(hi)) for lo, hi, _ in p["values"]]):
        extremes = [
            (min if kind == "min" else max)(values[i] for i in members) for kind, members in p["extremes"]
        ]
        result = Fraction(constant)
        result += sum((Fraction(a) * values[i] for i, a in direct), Fraction())
        result += sum((Fraction(a) * extremes[i] for i, a in extrema_terms), Fraction())
        candidates.append(result)
    low, high = min(candidates), max(candidates)
    return {
        "low": str(low),
        "high": str(high),
        "fits": {"=": low <= 0 <= high, "<=": low <= 0, ">=": high >= 0}[relation],
    }


def test_differential_relations_cancellation_extrema_and_i128_boundaries(
    engine: Path, tmp_path: Path
) -> None:
    rng = random.Random(281)
    cases = []
    for relation in ("=", "<=", ">="):
        for _ in range(80):
            values = []
            for _ in range(4):
                lo = rng.randint(-8, 7)
                hi = rng.randint(lo, 8)
                values.append([str(lo), str(hi), False])
            # Direct variable 0 repeats, and extrema use disjoint variables 1,2 and 3.
            direct = [[0, str(rng.randint(-3, 3))] for _ in range(3)]
            extremes = [[rng.choice(["min", "max"]), [1, 2]], ["min", [3]]]
            ext = [[0, str(rng.randint(-3, 3))], [1, str(rng.randint(-3, 3))]]
            cases.append(problem(values, extremes, relation, direct, ext, str(rng.randint(-4, 4))))
        for n in (2**63 - 1, 2**63, 2**127 - 1, 2**127, -(2**127), -(2**127) - 1):
            cases.append(
                problem([[str(n), str(n), True]], [], relation, [[0, "-3/2"], [0, "1/3"]], [], "1/7")
            )
        cases.extend(
            [
                problem([["-1/3", "2/3", False]], [], relation, [[0, "1"], [0, "-1"]], [], "0"),
                problem([], [], relation, [], [], "0"),
                problem([], [], relation, [], [], "1/3"),
                problem([], [], relation, [], [], "-1/3"),
            ]
        )
    result, output = invoke(engine, tmp_path, request(cases))
    assert result.returncode == 0, result.stderr
    reply = json.loads(output.read_text())
    assert reply == {
        "schema": "bettong.reply/2",
        "request_sha256": hashlib.sha256((tmp_path / "request.json").read_bytes()).hexdigest(),
        "plan": PLAN,
        "results": [dict(ordinal=i, **oracle(case)) for i, case in enumerate(cases)],
    }


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda r: r.update(schema="bettong.engine/2"), "invalid_request"),
        (lambda r: r.update(operation="other"), "invalid_request"),
        (lambda r: r.update(plan="A" * 64), "invalid_request"),
        (lambda r: r.update(plan="a" * 63), "invalid_request"),
        (lambda r: r.update(extra=1), "invalid_request"),
        (lambda r: r.pop("plan"), "invalid_request"),
        (lambda r: r.update(problems=[{}]), "invalid_request"),
        (lambda r: r.update(problems=[problem([], [], "!=", [], [])]), "invalid_problem"),
        (lambda r: r.update(problems=[{"values": [], "extremes": [], "equations": []}]), "invalid_problem"),
        (lambda r: r.update(problems=[problem([["2", "1", False]], [], "=", [], [])]), "unsupported_problem"),
        (lambda r: r.update(problems=[problem([["0", "1", True]], [], "=", [], [])]), "unsupported_problem"),
        (
            lambda r: r.update(problems=[problem([["1/2", "1/2", True]], [], "=", [], [])]),
            "unsupported_problem",
        ),
        (
            lambda r: r.update(problems=[problem([["0", "1", False]], [["min", []]], "=", [], [])]),
            "invalid_problem",
        ),
        (
            lambda r: r.update(problems=[problem([["0", "1", False]], [["max", [0, 0]]], "=", [], [])]),
            "unsupported_problem",
        ),
        (
            lambda r: r.update(
                problems=[problem([["0", "1", False]], [["max", [0]]], "=", [[0, "1"]], [[0, "1"]])]
            ),
            "unsupported_problem",
        ),
        (
            lambda r: r.update(problems=[problem([["0", "1", False]], [], "=", [[1, "1"]], [])]),
            "invalid_problem",
        ),
        (lambda r: r.update(problems=[problem([], [], "=", [], [[0, "1"]])]), "invalid_problem"),
        (lambda r: r.update(problems=[problem([], [], "=", [], [], "2/4")]), "invalid_number"),
        (lambda r: r.update(problems=[problem([], [], "=", [], [], "1/0")]), "invalid_number"),
        (lambda r: r.update(problems=[problem([], [], "=", [], [], "9" * 1001)]), "number_too_long"),
        (lambda r: r.update(problems=[problem([], [], "=", [], [])] * 1025), "work_limit"),
    ],
)
def test_refusals_are_atomic(engine: Path, tmp_path: Path, mutate: Any, code: str) -> None:
    payload = request([problem([], [], "=", [], [])])
    mutate(payload)
    result, output = invoke(engine, tmp_path, payload)
    assert result.returncode != 0
    assert json.loads(result.stderr) == {"code": code}
    assert not output.exists()


def test_malformed_json_and_existing_output_fail_closed(engine: Path, tmp_path: Path) -> None:
    result, output = invoke(engine, tmp_path, b'{"schema":', raw=True)
    assert result.returncode != 0 and json.loads(result.stderr) == {"code": "invalid_request"}
    assert not output.exists()
    output.write_text("existing")
    result, output = invoke(engine, tmp_path, request([]))
    assert result.returncode != 0 and json.loads(result.stderr) == {"code": "output_error"}
    assert output.read_text() == "existing"


def test_work_boundaries_and_atomic_batch(engine: Path, tmp_path: Path) -> None:
    empty = problem([], [], "=", [], [])
    result, output = invoke(engine, tmp_path, request([empty] * 1024))
    assert result.returncode == 0, result.stderr
    assert len(json.loads(output.read_text())["results"]) == 1024
    output.unlink()
    large = problem([["0", "0", True]] * 4096, [], "=", [[4095, "1"]], [])
    result, output = invoke(engine, tmp_path, request([large]))
    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text())["results"] == [
        {"ordinal": 0}
        | oracle(large | {"values": [["0", "0", True]], "equations": [["=", [[0, "1"]], [], "0"]]})
    ]
    output.unlink()
    too_many = problem([["0", "0", True]] * 4097, [], "=", [], [])
    result, output = invoke(engine, tmp_path, request([empty, too_many]))
    assert result.returncode != 0
    assert json.loads(result.stderr) == {"code": "invalid_problem"}
    assert not output.exists()


def test_disjointness_is_required_across_distinct_extrema(engine: Path, tmp_path: Path) -> None:
    value = problem([["0", "1", False]], [["min", [0]], ["max", [0]]], "=", [], [[0, "1"], [1, "-1"]])
    result, output = invoke(engine, tmp_path, request([value]))
    assert result.returncode != 0
    assert json.loads(result.stderr) == {"code": "unsupported_problem"}
    assert not output.exists()


@pytest.mark.parametrize("terms", [[[0, "0"]], [[0, "1"], [0, "-1"]]])
def test_zero_coefficient_does_not_erase_overlap(engine: Path, tmp_path: Path, terms: list) -> None:
    case = problem([["0", "1", False]], [["max", [0]]], "=", terms, [[0, "1"]])
    result, output = invoke(engine, tmp_path, request([case]))
    assert result.returncode != 0
    assert json.loads(result.stderr) == {"code": "unsupported_problem"}
    assert not output.exists()
