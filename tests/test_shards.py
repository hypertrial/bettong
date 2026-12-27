"""Scheduling must preserve every test while isolating measurement-sensitive work."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "verification_runner", Path(__file__).resolve().parents[1] / "scripts" / "verification_runner.py"
)
assert _spec is not None and _spec.loader is not None
_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_runner)


def test_schedule_preserves_collection_and_isolates_slow_cases() -> None:
    slow = sorted(_runner.SLOW)
    collection = [
        "tests/test_cli.py::test_a[0]",
        "tests/test_cli.py::test_a[1]",
        "tests/test_engine_protocol.py::test_one",
        "tests/test_engine_protocol.py::test_two",
        "tests/test_second_timing.py::test_time",
        *slow,
    ]
    shards, isolated = _runner.schedule(collection, 4)
    selected = [node for group in shards + isolated for node in group]
    assert sorted(selected) == sorted(collection)
    assert isolated == [["tests/test_second_timing.py::test_time"], *[[node] for node in slow]]
    assert any(set(group) >= set(collection[2:4]) for group in shards)
    assert any(set(group) >= set(collection[:2]) for group in shards)
    assert (shards, isolated) == _runner.schedule(collection, 4)


def test_schedule_balances_known_costs_and_keeps_order() -> None:
    nodes = [f"tests/test_cli.py::test_{i}" for i in range(8)]
    shards, isolated = _runner.schedule(nodes, 4)
    assert isolated == []
    assert [len(shard) for shard in shards] == [2, 2, 2, 2]
    for shard in shards:
        assert shard == sorted(shard, key=nodes.index)


@pytest.mark.parametrize("workers", [0, 9, -1])
def test_invalid_worker_count_rejected(workers: int) -> None:
    with pytest.raises(ValueError):
        _runner.schedule([], workers)


def test_skip_policy_remains_fail_closed() -> None:
    slow = next(iter(_runner.SLOW))
    reason = "slow; set BETTONG_SLOW=1"
    assert _runner.allowed_skip(slow, reason, False, False)
    assert not _runner.allowed_skip(slow, reason, True, False)
    assert not _runner.allowed_skip("tests/test_cli.py::test_a", reason, False, False)
    lean = "tests/test_lean_checker.py::test_a"
    assert not _runner.allowed_skip(lean, "the Lean checker is not built", False, True)


@pytest.mark.parametrize("shards", [[[]], [["a", "a"]], [["a", "other"]]])
def test_partition_rejects_missing_duplicate_or_extra(shards: list[list[str]]) -> None:
    with pytest.raises(RuntimeError):
        _runner.audit_partition(["a", "b"], shards, [])


def test_partition_rejects_duplicate_collection() -> None:
    with pytest.raises(RuntimeError):
        _runner.audit_partition(["a", "a"], [["a", "a"]], [])
