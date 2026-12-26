"""Late lab verdicts still participate in independent checks and replay."""

from pathlib import Path

from test_replaykit import bare, make_parts, make_record, refusal, write_kit

from bettong.audit import audit_failures
from bettong.canonical import seal_record
from bettong.replaykit import verify_replay_kit
from bettong.solver import FakeSolver, Verdict, run_solver
from bettong.testing import frozen_contract


def late_parts() -> dict:
    # widget-1 is a previously seen unit under a changed checker; widget-2 is new.
    # Both raw decisions agree with the second reader, but only the latter is timely.
    contract = frozen_contract(promotion={"min_coverage": "1/2", "max_inconclusive": 1})
    old = make_record("widget-1", contract)
    old = seal_record({**old, "verdict": "UNKNOWN", "late": ["lab"]})
    new = make_record("widget-2", contract)
    parts = bare(make_parts(contract=contract, records=[old, new]))
    second = parts["audit"]["second_reader"]
    second["rows"] = {table: 2 for table in second["rows"]}
    second["verdicts"]["mean"] = {"agreed": 2, "first_decides": 0, "second_decides": 0}
    return parts


def test_second_reader_compares_raw_decisions_but_coverage_uses_timely_verdicts() -> None:
    parts = late_parts()
    audit = parts["audit"]
    assert audit["claims"]["mean"]["inconclusive"] == 1
    assert audit["claims"]["mean"]["contradictory"] == 1
    failures = audit_failures(audit, parts["contract"], parts["evidence"])
    assert "audit_mismatch" not in {failure["code"] for failure in failures}
    assert "claim_coverage_below_minimum" not in {failure["code"] for failure in failures}


def test_kit_replays_a_late_raw_decision_and_refuses_a_contrary_derivation(tmp_path: Path) -> None:
    parts = late_parts()
    original = parts["evidence"][0][0]
    assert (original["verdict"], original["with_late"]) == ("UNKNOWN", "SAT")
    kit = write_kit(tmp_path / "honest", parts)
    calls = []

    def solver(payload: str, timeout: float):
        calls.append(payload)
        return run_solver(payload, timeout)

    result = verify_replay_kit(kit, solver=solver)
    assert original["derivation"]["payload"] in calls
    assert result.verified == 1  # the timely record only
    # The timely record verifies; an unavailable method for the late decision still blocks.
    no_late = FakeSolver([Verdict.UNAVAILABLE, Verdict.UNSAT])
    incomplete = verify_replay_kit(kit, solver=no_late)
    assert incomplete.verified == 1
    assert incomplete.blocking is not None
    assert not incomplete.fully_replayed

    # Keep the declared verdict, but give the late record the other unit's UNSAT derivation.
    forged = seal_record({**original, "derivation": parts["evidence"][0][1]["derivation"]})
    forged_parts = bare(make_parts(contract=parts["contract"], records=[forged, parts["evidence"][0][1]]))
    forged_parts["audit"]["second_reader"] = parts["audit"]["second_reader"]
    refusal(
        lambda: verify_replay_kit(write_kit(tmp_path / "forged", forged_parts), solver=run_solver),
        "verdict_mismatch",
    )


def test_qualification_replays_the_raw_decision_of_a_late_lab_record(monkeypatch) -> None:
    from types import SimpleNamespace

    from bettong import pipeline
    from bettong.evidence import replayer

    parts = late_parts()
    record = parts["evidence"][0][0]
    contract = parts["contract"]
    run = SimpleNamespace(contract=contract, adapters=SimpleNamespace(replay=None, lean=None))
    under = replayer(contract)
    monkeypatch.setattr(pipeline, "replace", lambda obj, **_: obj)
    monkeypatch.setattr(pipeline, "_index", lambda _: {"packs": []})
    monkeypatch.setattr(pipeline, "_evidence", lambda *_: None)
    monkeypatch.setattr(pipeline, "_population_of", lambda *_: None)
    monkeypatch.setattr(pipeline, "checked_packs", lambda *_, **__: [({"claim_id": "mean"}, [record])])
    monkeypatch.setattr(pipeline, "_time_left", lambda _: 30)
    monkeypatch.setattr(pipeline, "_solve", lambda _, payload, timeout: run_solver(payload, timeout))

    _, _, _, recorded, ours, replay = next(pipeline._replayed(run, under, against_population=True))
    assert (recorded, ours) == ("SAT", False)
    assert replay().status == "verified"

    forged = seal_record({**record, "derivation": parts["evidence"][0][1]["derivation"]})
    monkeypatch.setattr(pipeline, "checked_packs", lambda *_, **__: [({"claim_id": "mean"}, [forged])])
    *_, replay_forged = next(pipeline._replayed(run, under, against_population=True))
    refusal(replay_forged, "verdict_mismatch")
