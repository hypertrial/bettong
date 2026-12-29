"""Synthetic one-group checks with the local proof checker."""

from pathlib import Path

import pytest

from bettong.canonical import file_sha256
from bettong.reconcile_rules import declaration, evaluate


@pytest.fixture
def checker(monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    # The real executable is exercised in test_lean_checker and on the installed wheel.
    monkeypatch.setattr(
        "bettong.reconcile_rules.check_lines", lambda command, timeout, lines: [True] * len(lines)
    )
    return Path(__file__), file_sha256(Path(__file__))


def test_exact_sum_and_difference(checker: tuple[Path, str]) -> None:
    spec = declaration(["01", "1"], "The source states exact counts")
    for total, verdict, difference in [("5", "SAT", "0"), ("6", "UNSAT", "-1")]:
        result = evaluate(spec, [("01", "-2"), ("1", "7")], [total], *checker)
        assert (result["verdict"], result["difference"], result["proof"]) == (verdict, difference, "accepted")
        assert result["questions"]
        assert (result["duplicates"], result["missing"], result["extra"]) == ([], [], [])


def test_incomplete_population_is_unknown(checker: tuple[Path, str]) -> None:
    spec = declaration(["a", "b"], "Exact")
    result = evaluate(spec, [("a", "2"), ("a", "3"), ("c", "1")], ["6"], *checker)
    assert result["verdict"] == "UNKNOWN"
    assert (result["duplicates"], result["missing"], result["extra"]) == (["a"], ["b"], ["c"])
    assert result["difference"] is None


@pytest.mark.parametrize(
    "rows,reports",
    [
        ([("a", "")], ["0"]),
        ([("a", "1")], []),
        ([("a", "1")], ["1", "1"]),
        ([("a", "1.0")], ["1"]),
        ([("a", "1/1")], ["1"]),
    ],
)
def test_missing_or_non_integer_input_is_unknown(
    checker: tuple[Path, str], rows: list[tuple[str, str]], reports: list[str]
) -> None:
    result = evaluate(declaration(["a"], "Exact"), rows, reports, *checker)
    assert result["verdict"] == "UNKNOWN"
    assert result["proof"] == "inapplicable"
    assert result["difference"] is None


def test_wrong_checker_pin_fails(checker: tuple[Path, str]) -> None:
    with pytest.raises(ValueError):
        evaluate(declaration(["a"], "Exact"), [("a", "1")], ["1"], checker[0], "0" * 64)


@pytest.mark.parametrize("ids,basis", [(["a", "a"], "Exact"), ([""], "Exact"), (["a"], "")])
def test_bad_declaration_is_refused(ids: list[str], basis: str) -> None:
    with pytest.raises(ValueError):
        declaration(ids, basis)


def test_checker_rejection_fails(checker: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "bettong.reconcile_rules.check_lines", lambda command, timeout, lines: [False] * len(lines)
    )
    with pytest.raises(ValueError):
        evaluate(declaration(["a"], "Exact"), [("a", "1")], ["1"], *checker)


def test_empty_population_is_not_decisive(checker: tuple[Path, str]) -> None:
    result = evaluate(declaration([], "Exact"), [], ["0"], *checker)
    assert result["verdict"] == "UNKNOWN"
    assert result["difference"] is None


@pytest.mark.parametrize(
    ("method", "report"), [("min", "-7"), ("max", "3"), ("mean", "-1/3"), ("count", "3")]
)
def test_negative_values_ties_and_repeating_means(checker, method, report):
    rule = declaration(["01", "02", "03"], "Exact counts", method)
    rows = [("01", "-7"), ("02", "3"), ("03", "3")]
    exact = evaluate(rule, rows, [report], *checker)
    assert exact["verdict"] == "SAT" and exact["recomputed"] == report
    broken = evaluate(rule, rows[:2] + [rows[1]], [report], *checker)
    assert broken["verdict"] == "UNKNOWN" and broken["missing"] == ["03"]
    missing = evaluate(rule, [("01", ""), *rows[1:]], [report], *checker)
    assert missing["verdict"] == ("SAT" if method == "count" else "UNKNOWN")
    if method == "mean":
        assert evaluate(rule, rows, ["-0.333"], *checker)["verdict"] == "UNSAT"


@pytest.mark.parametrize("change", ["swap", "duplicate", "truncated", "wrong", "rejected", "extra"])
def test_ordered_frames_fail_closed(change, monkeypatch):
    from bettong import leanbridge
    from bettong.errors import BlockedError

    lines = [b"0.0\tsame", b"1.0\tsame"]
    a, b = [line + b"\ttrue\n" for line in lines]
    bad = {
        "swap": b + a,
        "duplicate": a + a,
        "truncated": a + b[:-1],
        "wrong": a + b.replace(b"same", b"diff"),
        "rejected": a + b.replace(b"true", b"false"),
        "extra": a + b + a,
    }[change]
    monkeypatch.setattr(leanbridge, "_run", lambda *args: (0, bad))
    with pytest.raises(BlockedError) as err:
        leanbridge.check_lines(["fake", "--batch-v1"], 1, lines)
    assert err.value.code == "redecider_failed"


def test_bounded_batches_atomic_and_timed(tmp_path):
    import time

    from bettong.errors import BlockedError
    from bettong.reconcile_rules import ProofBatch

    path = tmp_path / "proof"
    path.write_bytes(b"checker")
    batch = ProofBatch(path, file_sha256(path), time.monotonic() + 10)
    calls = []

    def check(cmd, seconds, lines):
        assert 0 < seconds <= 10 and cmd[-1] == "--batch-v1"
        calls.append(lines)
        return [len(calls) == 1] * len(lines)

    claims = [batch.add({"questions": ["q"]}) for _ in range(65)]
    with pytest.raises(ValueError):
        batch.finish(check)
    assert list(map(len, calls)) == [64, 1] and calls[1] == [b"64.0\tq"]
    assert all(c["proof"] == "pending" for c in claims)
    batch.add({"questions": ["x" * 524288]})
    with pytest.raises(BlockedError) as err:
        batch.finish(lambda cmd, seconds, lines: [True] * len(lines))
    assert err.value.code == "budget_exceeded"
    batch = ProofBatch(path, file_sha256(path), time.monotonic() + 10)
    claim = batch.add({"questions": ["a"]})

    def replace(cmd, seconds, lines):
        path.write_bytes(b"changed")
        return [True]

    with pytest.raises(ValueError):
        batch.finish(replace)
    assert claim["proof"] == "pending"
