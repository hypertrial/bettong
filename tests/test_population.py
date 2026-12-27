"""Independent agreement, ordering and population search regressions."""

import hashlib
import io
import json
import random

import pytest

from bettong.errors import BettongError
from bettong.population import Projection, Search, search


def pin(data: bytes) -> Projection:
    return Projection(hashlib.sha256(data).hexdigest(), len(data), data.count(b"\n"))


def data(rows: list[tuple]) -> bytes:
    return b"".join(("\t".join(map(str, r)) + "\n").encode() for r in rows)


def run(
    target: bytes,
    candidates: bytes,
    shifts: tuple[int, ...] = (0,),
    *,
    fields: int = 2,
    second_target: bytes | None = None,
    second_candidate: bytes | None = None,
    target_pin: Projection | None = None,
    budget: int = 100000,
) -> tuple[dict, list, list]:
    spec = Search("a" * 64, target_pin or pin(target), pin(candidates), fields, shifts, budget)
    sources = (
        io.BytesIO(target),
        io.BytesIO(target if second_target is None else second_target),
        io.BytesIO(candidates),
        io.BytesIO(candidates if second_candidate is None else second_candidate),
    )
    observed = []
    out = io.BytesIO()

    def barrier(contract: str) -> None:
        assert all(f.read() == b"" for f in sources)
        assert out.getvalue() == b""
        observed.append(contract)

    receipt = search(spec, sources[:2], sources[2:], barrier, out)
    assert receipt["sha256"] == hashlib.sha256(out.getvalue()).hexdigest()
    assert receipt["size"] == len(out.getvalue())
    return receipt, [json.loads(line) for line in out.getvalue().splitlines()], observed


def test_midnight_ties_subject_exclusion_and_incomplete() -> None:
    target = data([(1439, "t", "station", 1, 2), (1440, "u", "station", 1, 2)])
    candidates = data(
        [
            (1440, "a", "station", 1, 2),
            (1440, "b", "other", 1, 2),
            (1440, "c", "other", 1, 2),
            (1440, "d", "x", "", 2),
        ]
    )
    receipt, results, observed = run(target, candidates, (-1, 0, 1))
    assert len(observed) == 1
    assert [r[:4] for r in results] == [
        [1439, "t", "station", -1],
        [1439, "t", "station", 0],
        [1439, "t", "station", 1],
        [1440, "u", "station", -1],
        [1440, "u", "station", 0],
        [1440, "u", "station", 1],
    ] or sorted((r[0], r[1], r[3]) for r in results) == sorted(
        (stamp, key, shift) for stamp, key in [(1439, "t"), (1440, "u")] for shift in (-1, 0, 1)
    )
    by_key = {(r[1], r[3]): r[4] for r in results}
    assert by_key[("t", 1)] == [["b", "other"], ["c", "other"]]
    assert by_key[("u", 0)] == [["b", "other"], ["c", "other"]]
    assert receipt["tied"] == 2 and receipt["none"] == 4 and receipt["incomplete_candidates"] == 1


def test_empty_population_crosses_barrier_and_produces_empty_result() -> None:
    receipt, rows, observed = run(b"", b"")
    assert rows == [] and len(observed) == 1 and receipt["rows"] == 0


@pytest.mark.parametrize("table,alter", [("target", b"extra\n"), ("candidate", b"extra\n")])
def test_disagreement_including_extra_eof_never_reaches_barrier(table: str, alter: bytes) -> None:
    t, c = data([(0, "t", "s", 1, 2)]), data([(0, "c", "x", 1, 2)])
    with pytest.raises(BettongError) as error:
        run(
            t,
            c,
            second_target=t + alter if table == "target" else None,
            second_candidate=c + alter if table == "candidate" else None,
        )
    assert error.value.code == "population_invalid"


@pytest.mark.parametrize(
    "bad",
    [
        b"0\tt\ts\t1\t2",
        b"0\tt\ts\t01\t2\n",
        b"0\tt\ts\t\t2\n",
        b"1\tb\ts\t1\t2\n0\ta\ts\t1\t2\n",
        b"0\ta\ts\t1\t2\n0\ta\ts\t1\t2\n",
    ],
)
def test_invalid_target_rejected_before_agreement(bad: bytes) -> None:
    with pytest.raises(BettongError) as error:
        run(bad, b"")
    assert error.value.code == "population_invalid"


def test_wrong_digest_and_output_limit_refuse() -> None:
    t = data([(0, "t", "s", 1, 2)])
    with pytest.raises(BettongError):
        run(t, b"", target_pin=Projection("0" * 64, len(t), 1))
    with pytest.raises(BettongError):
        run(t, b"", budget=1)


def test_differential_against_brute_force_with_interleaved_shifted_cursors() -> None:
    rng = random.Random(917)
    targets = [
        (minute, f"t{idx:02}", f"s{idx % 4}", rng.randrange(3), rng.randrange(3))
        for idx, minute in enumerate(sorted(rng.randrange(-5, 7) for _ in range(30)))
    ]
    candidates = [
        (minute, f"c{idx:02}", f"s{idx % 5}", rng.randrange(3), rng.randrange(3))
        for idx, minute in enumerate(sorted(rng.randrange(-8, 10) for _ in range(60)))
    ]
    shifts = (-3, -1, 0, 2, 4)
    receipt, actual, _ = run(data(targets), data(candidates), shifts)
    expected = []
    for minute, key, subject, *values in targets:
        for shift in shifts:
            matches = [
                [k, s] for cm, k, s, *v in candidates if cm == minute + shift and s != subject and v == values
            ]
            expected.append([minute, key, subject, shift, matches])
    assert sorted(actual) == sorted(expected)
    assert receipt["rows"] == len(expected)
    assert receipt["none"] == sum(not x[4] for x in expected)
    assert receipt["unique"] == sum(len(x[4]) == 1 for x in expected)
    assert receipt["tied"] == sum(len(x[4]) > 1 for x in expected)


def test_group_limit_and_shift_validation() -> None:
    group = b"".join(f"0\tk{i:05}\ts\t1\t2\n".encode() for i in range(65537))
    with pytest.raises(BettongError) as error:
        run(group, b"")
    assert error.value.code == "population_invalid"
    for shifts in ((), (0, 0), (1, 0), (2**31,), tuple(range(17))):
        with pytest.raises(BettongError) as error:
            run(b"", b"", shifts)
        assert error.value.code == "population_invalid"


def test_barrier_failure_prevents_output() -> None:
    target = data([(0, "t", "s", 1, 2)])
    spec = Search("a" * 64, pin(target), pin(b""), 2, (0,), 1000)
    output = io.BytesIO()

    def deny(contract: str) -> None:
        raise RuntimeError("commit failed")

    with pytest.raises(RuntimeError, match="commit failed"):
        search(spec, (io.BytesIO(target), io.BytesIO(target)), (io.BytesIO(), io.BytesIO()), deny, output)
    assert output.getvalue() == b""


def test_substitution_of_secondary_after_barrier_refuses_receipt() -> None:
    target = data([(0, "t", "s", 1, 2)])
    spec = Search("b" * 64, pin(target), pin(b""), 2, (0,), 1000)
    other = io.BytesIO(target)

    def change(_: str) -> None:
        other.seek(0)
        other.write(b"1")

    with pytest.raises(BettongError, match="Invalid population"):
        search(spec, (io.BytesIO(target), other), (io.BytesIO(), io.BytesIO()), change, io.BytesIO())


@pytest.mark.parametrize("kind", ["same", "symbolic", "hard"])
def test_opened_reader_files_must_be_distinct(tmp_path, kind):
    original = tmp_path / "a"
    original.write_bytes(b"")
    alias = tmp_path / "b"
    if kind == "same":
        alias = original
    elif kind == "hard":
        alias.hardlink_to(original)
    else:
        alias.symlink_to(original)
    spec = Search("a" * 64, pin(b""), pin(b""), 2, (0,), 100)
    seen = []
    with original.open("rb") as a, alias.open("rb") as b, pytest.raises(BettongError) as exc:
        search(spec, (a, b), (io.BytesIO(), io.BytesIO()), seen.append, io.BytesIO())
    assert exc.value.code == "population_invalid" and not seen
