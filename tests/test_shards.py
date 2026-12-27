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


def test_redecision_timeout_cases_run_in_the_isolated_wave() -> None:
    case = next(iter(_runner.SERIAL_TESTS))
    nodes = [
        f"{case}[error-qualify_investigation]",
        f"{case}[hang-attest_publication]",
        "tests/test_cli.py::test_a",
    ]
    for workers in (1, 2, 4, 8):
        for slow in (False, True):
            shards, isolated = _runner.execution_plan(nodes, workers, slow)
            assert isolated == [nodes[:2]]
            _runner.audit_partition(nodes, shards, isolated)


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
    stream = "tests/test_stream_certificates.py::test_certificates_checked_by_lean[1.0-daily-max]"
    assert _runner.allowed_skip(stream, "the Lean checker is not built", False, False)
    assert not _runner.allowed_skip(stream, "the Lean checker is not built", True, True)
    assert not _runner.allowed_skip(stream, "other", False, False)
    assert not _runner.allowed_skip(
        "tests/test_stream_certificates.py::test_unknown_is_not_certified",
        "the Lean checker is not built",
        False,
        False,
    )
    lean = "tests/test_lean_checker.py::test_a"
    assert not _runner.allowed_skip(lean, "the Lean checker is not built", False, True)


@pytest.mark.parametrize("shards", [[[]], [["a", "a"]], [["a", "other"]]])
def test_partition_rejects_missing_duplicate_or_extra(shards: list[list[str]]) -> None:
    with pytest.raises(RuntimeError):
        _runner.audit_partition(["a", "b"], shards, [])


def test_partition_rejects_duplicate_collection() -> None:
    with pytest.raises(RuntimeError):
        _runner.audit_partition(["a", "a"], [["a", "a"]], [])


def test_expensive_module_fixtures_are_bounded() -> None:
    demo = [f"tests/test_demo.py::test_{i}" for i in range(16)]
    packs = [f"tests/test_evidence_packs.py::test_{i}" for i in range(20)]
    shards, isolated = _runner.schedule(demo + packs, 8)
    assert not isolated
    assert sum(any(node in group for node in demo) for group in shards) == 1
    assert sum(any(node in group for node in packs) for group in shards) <= 2
    _runner.audit_partition(demo + packs, shards, isolated)


def test_outliers_affect_balancing_without_dropping_work() -> None:
    heavy = [
        f"tests/test_can_promote.py::test_junk_at_any_depth_never_raises[{case}]"
        for case in ("audit", "evidence", "contract", "attestation")
    ]
    nodes = heavy + [f"tests/test_cli.py::test_{i}" for i in range(30)]
    shards, isolated = _runner.schedule(nodes, 4)
    _runner.audit_partition(nodes, shards, isolated)
    assert all(sum(node in shard for node in heavy) == 1 for shard in shards)


@pytest.mark.parametrize("workers", [1, 2, 3, 4, 8])
@pytest.mark.parametrize("slow", [False, True])
def test_memory_processes_have_dedicated_slots_and_timing_runs_alone(workers, slow):
    timing = "tests/test_second_timing.py::test_time"
    nodes = [f"tests/test_cli.py::test_{i}" for i in range(20)] + [timing, *sorted(_runner.SLOW)]
    shards, isolated = _runner.execution_plan(nodes, workers, slow)
    assert len(shards) <= workers
    assert [timing] in isolated
    for node in _runner.SLOW:
        assert [node] in (shards if slow and workers > 2 else isolated)
    _runner.audit_partition(nodes, shards, isolated)
