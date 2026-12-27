"""Synthetic durable population run and failure-boundary checks."""

import hashlib
from pathlib import Path

import pytest

from bettong import population_run
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.population import Projection, Search
from bettong.population_check import recheck

OPERATOR = Actor("operator", "widget-operator", "operator-session")
VERIFIER = Actor("verifier", "widget-verifier", "verifier-session")


def projection(data: bytes) -> Projection:
    return Projection(hashlib.sha256(data).hexdigest(), len(data), data.count(b"\n"))


@pytest.fixture
def inputs(tmp_path: Path):
    targets = b"0\tt\ts\t1\t2\n"
    candidates = b"0\ta\tx\t1\t2\n0\tb\ty\t1\t2\n1\tc\tz\t\t2\n"
    paths = []
    for i, contents in enumerate((targets, targets, candidates, candidates)):
        path = tmp_path / f"input{i}"
        path.write_bytes(contents)
        paths.append(path)
    spec = Search("a" * 64, projection(targets), projection(candidates), 2, (0, 1), 10000)
    return spec, tmp_path / "output", tuple(paths[:2]), tuple(paths[2:]), tmp_path / "verification.jsonl"


def run(case, *, actor=OPERATOR, targets=None, candidates=None):
    spec, root, t, c, _ = case
    return population_run.run_search(spec, "widget-study", actor, root, targets or t, candidates or c)


def actions(root: Path):
    path = root / "history.jsonl"
    return [event["action"] for event in Ledger(path).events()] if path.exists() else []


def test_complete_run_and_independent_recheck(inputs):
    spec, root, targets, candidates, verification = inputs
    head = run(inputs)
    ledger = Ledger(root / "history.jsonl")
    events = ledger.events()
    assert [event["action"] for event in events] == ["freeze", "agreement", "candidate"]
    assert ledger.head()["hash"] == head
    assert all(
        event["actor"] == OPERATOR.to_dict() and event["investigation"] == "widget-study" for event in events
    )
    receipt = recheck(spec, root, targets, candidates, "widget-study", head, VERIFIER, verification)
    assert isinstance(receipt, dict)
    assert verification.is_file()


def test_existing_destination_is_unchanged(inputs):
    root = inputs[1]
    root.mkdir()
    sentinel = root / "keep"
    sentinel.write_bytes(b"existing")
    with pytest.raises((BettongError, OSError, ValueError)):
        run(inputs)
    assert sentinel.read_bytes() == b"existing"
    assert actions(root) == []


@pytest.mark.parametrize("fault", ["alias", "difference", "invalid", "role"])
def test_invalid_inputs_cannot_publish(inputs, fault):
    targets = inputs[2]
    actor = OPERATOR
    if fault == "alias":
        targets = (targets[0], targets[0])
    elif fault == "difference":
        targets[1].write_bytes(b"0\tt\ts\t2\t2\n")
    elif fault == "invalid":
        targets[0].write_bytes(b"malformed\n")
    else:
        actor = VERIFIER
    with pytest.raises((BettongError, OSError, ValueError)):
        run(inputs, actor=actor, targets=targets)
    assert "candidate" not in actions(inputs[1])


def test_failure_before_agreement_never_publishes(inputs, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("read failure")

    monkeypatch.setattr(population_run, "search", fail)
    with pytest.raises(OSError, match="read failure"):
        run(inputs)
    assert "agreement" not in actions(inputs[1])
    assert "candidate" not in actions(inputs[1])


def test_failure_after_agreement_never_publishes(inputs, monkeypatch):
    original = population_run.search

    def interrupted(spec, targets, candidates, agreed, sink):
        def barrier(binding):
            agreed(binding)
            raise OSError("interrupted after agreement")

        return original(spec, targets, candidates, barrier, sink)

    monkeypatch.setattr(population_run, "search", interrupted)
    with pytest.raises(OSError, match="interrupted after agreement"):
        run(inputs)
    assert "candidate" not in actions(inputs[1])
    stages = list(inputs[1].parent.glob(".output.stage-*"))
    assert len(stages) == 1
    assert actions(stages[0]) == ["freeze", "agreement"]


def test_result_metadata_write_failure_never_publishes(inputs, monkeypatch):
    original = population_run._write_metadata

    def interrupted(stage_fd, name, data):
        original(stage_fd, name, data)
        if name == "result.json":
            raise OSError("interrupted before candidate")

    monkeypatch.setattr(population_run, "_write_metadata", interrupted)
    with pytest.raises(OSError, match="interrupted before candidate"):
        run(inputs)
    assert "candidate" not in actions(inputs[1])


def test_destination_created_by_competing_writer_is_not_replaced(inputs, monkeypatch):
    root = inputs[1]
    original = population_run._publish
    injected = []

    def race(stage, destination, **kwargs):
        injected.append(True)
        destination.mkdir()
        (destination / "other-writer").write_bytes(b"keep")
        return original(stage, destination, **kwargs)

    monkeypatch.setattr(population_run, "_publish", race)
    with pytest.raises((BettongError, OSError, ValueError)):
        run(inputs)
    assert injected
    assert (root / "other-writer").read_bytes() == b"keep"
    assert actions(root) == []


def test_publication_failure_leaves_only_private_stage(inputs, monkeypatch):
    def interrupted(stage, destination, **kwargs):
        raise OSError("publication failed")

    monkeypatch.setattr(population_run, "_publish", interrupted)
    with pytest.raises(OSError, match="publication failed"):
        run(inputs)
    assert not inputs[1].exists()
    stages = list(inputs[1].parent.glob(".output.stage-*"))
    assert len(stages) == 1
    assert actions(stages[0]) == ["freeze", "agreement", "candidate"]


def test_stage_substitution_immediately_before_publication_refused(inputs, monkeypatch):
    original = population_run.sync_directory
    injected = []

    def swap(path):
        original(path)
        if path.name.startswith(".output.stage-") and not injected:
            injected.append(True)
            path.rename(path.with_name(path.name + ".original"))
            path.mkdir()
            (path / "substituted").write_bytes(b"not evidence")

    monkeypatch.setattr(population_run, "sync_directory", swap)
    with pytest.raises((BettongError, OSError, ValueError)):
        run(inputs)
    assert injected
    assert not inputs[1].exists()


@pytest.mark.parametrize("phase", ["before_agreement", "before_candidate"])
@pytest.mark.parametrize("fault", ["oversized", "fifo"])
def test_history_substitution_is_rejected_without_blocking(inputs, monkeypatch, phase, fault):
    import os
    import signal

    original = population_run.search
    injected = []

    def damage():
        (stage,) = inputs[1].parent.glob(".output.stage-*")
        path = stage / "history.jsonl"
        path.unlink()
        if fault == "fifo":
            os.mkfifo(path)
        else:
            path.write_bytes(b"x" * (65536 + 1))
        injected.append(True)

    def intercept(spec, targets, candidates, agreed, sink):
        if phase == "before_agreement":

            def barrier(binding):
                damage()
                return agreed(binding)

            return original(spec, targets, candidates, barrier, sink)
        result = original(spec, targets, candidates, agreed, sink)
        damage()
        return result

    def timeout(signum, frame):
        raise TimeoutError("history check blocked")

    monkeypatch.setattr(population_run, "search", intercept)
    previous = signal.signal(signal.SIGALRM, timeout)
    signal.setitimer(signal.ITIMER_REAL, 5)
    try:
        with pytest.raises((BettongError, OSError, ValueError)):
            run(inputs)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert injected
    assert not inputs[1].exists()


def test_substitution_at_rename_cannot_return_a_candidate(inputs, monkeypatch):
    original = population_run._publish
    injected = []

    def swap(stage, destination, *, parent_fd):
        injected.append(parent_fd)
        stage.rename(stage.with_suffix(".held"))
        stage.mkdir()
        return original(stage, destination, parent_fd=parent_fd)

    monkeypatch.setattr(population_run, "_publish", swap)
    with pytest.raises(BettongError):
        run(inputs)
    assert injected and actions(inputs[1]) == []


def test_replacement_during_append_preserves_foreign_file(inputs, monkeypatch):
    original = Ledger.append
    changed = []

    def swap(ledger, event, **kwargs):
        if event["action"] == "agreement":
            ledger.path.rename(ledger.path.with_suffix(".original"))
            ledger.path.write_bytes(b"untouched")
            changed.append(ledger.path)
        return original(ledger, event, **kwargs)

    monkeypatch.setattr(Ledger, "append", swap)
    with pytest.raises(BettongError):
        run(inputs)
    assert len(changed) == 1 and changed[0].read_bytes() == b"untouched"
    assert not inputs[1].exists()


def test_stage_limit_blocks_first_append(inputs, monkeypatch):
    monkeypatch.setattr(population_run._StageLedger, "_byte_limit", 8)
    with pytest.raises(BettongError):
        run(inputs)
    (stage,) = inputs[1].parent.glob(".output.stage-*")
    assert (stage / "history.jsonl").read_bytes() == b""


@pytest.mark.parametrize("damage", ["none", "wrong", "replacement", "after_agreement", "before_rename"])
def test_receipt_must_survive_every_barrier(inputs, monkeypatch, damage):
    from dataclasses import replace

    spec, root, targets, candidates, _ = inputs
    path = root.parent / "receipt"
    source = b"synthetic extraction receipt"
    spec = replace(spec, provenance=hashlib.sha256(source).hexdigest())
    path.write_bytes(b"other" if damage == "wrong" else source)
    original = population_run.search

    def intercept(spec, left, right, agreed, sink):
        def barrier(digest):
            if damage == "replacement":
                substitute = root.parent / "other"
                substitute.write_bytes(source)
                substitute.replace(path)
            agreed(digest)
            if damage == "after_agreement":
                path.write_bytes(b"changed")

        return original(spec, left, right, barrier, sink)

    monkeypatch.setattr(population_run, "search", intercept)
    sync = population_run.sync_directory

    def mutate(stage):
        sync(stage)
        if damage == "before_rename":
            path.write_bytes(b"changed")

    monkeypatch.setattr(population_run, "sync_directory", mutate)

    def commit():
        return population_run.run_search(
            spec, "widget-study", OPERATOR, root, targets, candidates, provenance_path=path
        )

    if damage == "none":
        assert commit() == Ledger(root / "history.jsonl").head()["hash"]
    else:
        with pytest.raises(BettongError):
            commit()
        assert not root.exists()
