"""Error precedence and disappearing packs during worker dispatch."""

from types import SimpleNamespace

import pytest

from bettong import evidence
from bettong.canonical import sha256_hex
from bettong.errors import BettongError, ValidationError
from bettong.worker import Workers


@pytest.mark.parametrize("already_expired", [True, False])
def test_observed_integrity_error_wins_over_second_checker_budget(monkeypatch, tmp_path, already_expired):
    path = tmp_path / "pack"
    path.write_bytes(b"pack")
    record = {"subject": {"ref": "unit"}, "digest": "digest", "verdict": "SAT"}
    failure = ValidationError("forged", code="evidence_mismatch", next_action="Fix evidence.")
    under = SimpleNamespace(second=(["checker"], 10, 100), rules=None)
    monkeypatch.setattr(evidence, "received", lambda _: under)
    monkeypatch.setattr(evidence, "_parsed", lambda *args, **kwargs: [record])
    monkeypatch.setattr(evidence, "_replay_here", lambda *args: evidence._outcome(record, failure))
    monkeypatch.setattr(evidence, "_is_declared", lambda *args: True)
    clock = iter([99, 100] if already_expired else [99, 99, 99])
    monkeypatch.setattr(evidence.time, "monotonic", lambda: next(clock))

    def ask(*args):
        if already_expired:
            pytest.fail("checker started after deadline")
        raise evidence.out_of_time()

    monkeypatch.setattr(evidence, "ask_second", ask)
    job = (str(path), sha256_hex(b"pack"), 4, False, True, (), 0, None, None, object(), True, None)
    with pytest.raises(BettongError) as caught:
        evidence._check_pack_task(None, job)
    assert caught.value.code == "evidence_mismatch"
    assert record["verdict"] == "SAT"


def test_second_checker_genuine_budget_and_observed_refusal(monkeypatch):
    under = SimpleNamespace(second=(["checker"], 10, 100), rules=None)
    record = {"subject": {"grain": {"claim_id": "claim"}}, "derivation": {"payload": "{}"}, "rows": {}}
    monkeypatch.setattr(evidence, "checker_questions", lambda *args: [b"question"])
    monkeypatch.setattr(evidence, "_BATCH_LINES", 1)
    times = iter([99, 99, 100])
    monkeypatch.setattr(evidence.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(evidence, "check_lines", lambda *args: [False])
    with pytest.raises(BettongError) as caught:
        evidence.ask_second({0: record, 1: record}, under)
    assert caught.value.code == "verdict_mismatch"
    monkeypatch.setattr(evidence.time, "monotonic", lambda: 100)
    with pytest.raises(BettongError) as caught:
        evidence.ask_second({0: record}, under)
    assert caught.value.code == "budget_exceeded"


@pytest.mark.parametrize("count", [1, 2])
def test_pack_removed_after_dispatch_is_object_missing(tmp_path, count):
    path = tmp_path / "pack"
    path.write_bytes(b"pack")
    job = (str(path), sha256_hex(b"pack"), 4, False, True, (), 0, None, None, None, None, None)

    def jobs():
        path.unlink()
        yield job

    workers = Workers(count)
    try:
        with pytest.raises(BettongError) as caught:
            list(workers.run("check_pack", jobs(), packs=8))
        assert caught.value.code == "object_missing"
    finally:
        workers.close()


def test_later_batch_failure_cannot_erase_a_disproved_record(monkeypatch):
    under = SimpleNamespace(second=(["checker"], 10, 100), rules=None)
    record = {"subject": {"grain": {"claim_id": "claim"}}, "derivation": {"payload": "{}"}, "rows": {}}
    monkeypatch.setattr(evidence, "checker_questions", lambda *args: [b"one", b"two"])
    monkeypatch.setattr(evidence, "_BATCH_LINES", 1)
    monkeypatch.setattr(evidence.time, "monotonic", lambda: 99)

    def answer(command, limit, lines):
        if lines == [b"one"]:
            return [False]
        raise evidence.BlockedError("late", code="redecider_failed")

    monkeypatch.setattr(evidence, "check_lines", answer)
    assert evidence.ask_second({0: record}, under)[0].code == "verdict_mismatch"
