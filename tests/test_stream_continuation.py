"""Continuation checks use mocked verified ledger and asset boundaries."""

from contextlib import nullcontext
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from bettong import pipeline, stream_correction
from bettong.errors import BettongError
from bettong.ledger import RunState
from bettong.policy import Usage


@pytest.fixture
def opening(monkeypatch):
    contract_id, engine, prev, op_hash = (x * 64 for x in "abcd")
    pins = {"supersedes": "edition", "stream_history": "opening", "correction_checkpoint": "checkpoint"}
    counters = Usage(total_bytes=10, objects=2, runtime_seconds=3, solver_calls=1).to_dict()
    head = {"seq": 2, "hash": op_hash}
    actor = {"role": "operator", "agent_id": "operator", "session_id": "operator-session"}
    prior = {
        "seq": 1,
        "hash": prev,
        "engine": engine,
        "phase": "promote_publication",
        "status": "ok",
        "actor": actor,
        "outputs": {"edition": "edition", "claim": "claim"},
    }
    event = {
        "seq": 2,
        "hash": op_hash,
        "prev_hash": prev,
        "phase": "open_correction",
        "status": "ok",
        "action": "open private hourly correction",
        "actor": actor,
        "engine": engine,
        "investigation": "widgets",
        "inputs": {"contract": contract_id},
        "outputs": pins.copy(),
    }
    exposure = {
        "subject": {"promotion": prev, "edition": "edition", "claim": "claim"},
        "bindings": {"data": "root"},
        "head": {"seq": 1, "hash": prev},
    }
    checkpoint = {
        "ledger_head": {"seq": 1, "hash": prev},
        "contract_content_sha256": contract_id,
        "phase": "",
        "digests": {},
        "counters": counters.copy(),
    }
    assets = {
        "edition": {"claim_digest": "claim", "bindings": {"data": "root"}},
        "opening": {
            "schema": "bettong.hourly-correction-opening/1",
            "contract": contract_id,
            "version": 2,
            "prefix": "archive",
            "setup_head": prev,
            "predecessor": exposure,
        },
        "checkpoint": checkpoint,
    }
    events = [prior, event]
    ledger = SimpleNamespace(
        events=lambda: events,
        head=lambda: {"seq": len(events), "hash": events[-1]["hash"]},
        unchanged=lambda head: nullcontext(),
    )
    store = SimpleNamespace(
        max_total_bytes=1000,
        get_pointer=lambda name: "edition" if name == "stream_latest" else None,
        get_asset=lambda name: assets[name],
        require_writer=lambda: None,
        check_asset=lambda pin: None,
    )
    state = RunState("widgets", contract_id, "open_correction", pins.copy(), counters.copy(), head)
    run = SimpleNamespace(
        contract={"content_sha256": contract_id, "investigation": "widgets", "version": 2},
        state=state,
        ledger=ledger,
        store=store,
        actor=SimpleNamespace(**actor),
        usage=Usage.from_dict(counters),
        _commit_pending=False,
        state_path=None,
    )
    monkeypatch.setattr(stream_correction.stream_plan, "delta_mode", lambda c: True)
    monkeypatch.setattr(stream_correction, "_setup", lambda *a: [prior])
    monkeypatch.setattr(stream_correction.stream_edition, "prefix", lambda *a, **kw: (None, "archive"))
    monkeypatch.setattr(pipeline.native, "binding", lambda c: SimpleNamespace(sha256=engine))
    return SimpleNamespace(
        run=run,
        events=events,
        assets=assets,
        event=event,
        counters=counters,
        prev=prev,
        engine=engine,
        pins=pins,
        actor=actor,
    )


def test_opening_only_allows_next_intake_phase(opening):
    stream_correction.require_opening(opening.run, "register_sources")
    with pytest.raises(BettongError):
        stream_correction.require_opening(opening.run, "decode_population")
    with pytest.raises(BettongError):
        stream_correction.require_opening(opening.run, "check_population")


@pytest.mark.parametrize(
    "fault",
    [
        "stale_head",
        "no_capacity",
        "wrong_pointer",
        "candidate",
        "contract",
        "checkpoint_rollback",
        "event_outputs",
        "duplicate",
    ],
)
def test_opening_refuses_inconsistent_history(opening, fault):
    c, run = opening, opening.run
    if fault == "stale_head":
        run.state.ledger_head["hash"] = "f" * 64
    elif fault == "no_capacity":
        run.store.max_total_bytes = None
    elif fault == "wrong_pointer":
        run.store.get_pointer = lambda name: "other" if name == "stream_latest" else None
    elif fault == "candidate":
        run.store.get_pointer = lambda name: "edition" if name == "stream_latest" else "active"
    elif fault == "contract":
        run.contract["content_sha256"] = "0" * 64
    elif fault == "checkpoint_rollback":
        run.state.counters["total_bytes"] -= 1
    elif fault == "event_outputs":
        c.event["outputs"]["stream_history"] = "other"
    else:
        c.events.append({**c.event, "seq": 3, "hash": "e" * 64})
        run.state.ledger_head = run.ledger.head()
    with pytest.raises(BettongError):
        stream_correction.require_opening(run, "register_sources")


def test_failed_attempt_charge_cannot_be_rolled_back(opening):
    c, run = opening, opening.run
    charged = dict(c.counters, total_bytes=20)
    charge = RunState(
        "widgets",
        run.state.contract_content_sha256,
        "open_correction",
        c.pins.copy(),
        charged,
        {"seq": 2, "hash": c.event["hash"]},
    )
    c.assets["charge"] = asdict(charge)
    attempt = {
        "seq": 3,
        "hash": "e" * 64,
        "prev_hash": c.event["hash"],
        "phase": "register_sources",
        "actor": c.actor,
        "engine": c.engine,
        "investigation": "widgets",
        "status": "failed",
        "inputs": {"contract": run.state.contract_content_sha256},
        "outputs": {"register_sources_charge": "charge"},
    }
    c.events.append(attempt)
    run.state.ledger_head = run.ledger.head()
    with pytest.raises(BettongError):
        stream_correction.require_opening(run, "register_sources")
    run.state.counters["total_bytes"] = 20
    stream_correction.require_opening(run, "register_sources")


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_resume_saves_only_after_validation(opening, monkeypatch, status):
    from bettong.ledger import Actor

    c, run = opening, opening.run
    run.actor = Actor(**c.actor)
    old = run.state
    phase = "register_sources"
    c.assets["charge"] = asdict(old)
    outputs = {"register_sources_charge": "charge"}
    if status == "ok":
        outputs["sources"] = "new-sources"
    event = {
        "seq": 3,
        "hash": "e" * 64,
        "prev_hash": c.event["hash"],
        "phase": phase,
        "actor": c.actor,
        "status": status,
        "inputs": {"contract": old.contract_content_sha256, **old.digests},
        "outputs": outputs,
    }
    c.events.append(event)
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda r: None)
    checked, saved = [], []
    monkeypatch.setattr(stream_correction, "require_opening", lambda r, p: checked.append((r.state.phase, p)))
    monkeypatch.setattr(RunState, "save", lambda self, path: saved.append(self))
    stream_correction.resume_phase(run, trusted_event=event["hash"])
    assert checked == [(phase if status == "ok" else "open_correction", None)]
    assert saved == [run.state]
    assert run.state.ledger_head == {"seq": 3, "hash": event["hash"]}
    assert run.state.counters == old.counters
    assert run.state.phase == (phase if status == "ok" else old.phase)


def test_resume_failure_restores_state_before_writing(opening, monkeypatch):
    from bettong.ledger import Actor

    c, run = opening, opening.run
    run.actor = Actor(**c.actor)
    old = run.state
    c.assets["charge"] = asdict(old)
    event = {
        "seq": 3,
        "hash": "e" * 64,
        "prev_hash": c.event["hash"],
        "phase": "register_sources",
        "actor": c.actor,
        "status": "ok",
        "inputs": {"contract": old.contract_content_sha256, **old.digests},
        "outputs": {"register_sources_charge": "charge"},
    }
    c.events.append(event)
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda r: None)

    def reject(*args):
        raise ValueError("rejected")

    monkeypatch.setattr(stream_correction, "require_opening", reject)
    saved = []
    monkeypatch.setattr(RunState, "save", lambda self, path: saved.append(self))
    with pytest.raises(BettongError):
        stream_correction.resume_phase(run, trusted_event=event["hash"])
    assert run.state is old
    assert not saved


def append_intake(c, phase, status, counters, outputs=None):
    run = c.run
    previous = run.state
    key = phase + "_charge"
    charge_name = f"charge-{len(c.events)}"
    c.assets[charge_name] = asdict(
        RunState(
            "widgets",
            previous.contract_content_sha256,
            previous.phase,
            previous.digests.copy(),
            counters.copy(),
            previous.ledger_head.copy(),
        )
    )
    result = {key: charge_name, **(outputs or {})}
    inputs = {"contract": previous.contract_content_sha256, **previous.digests}
    event = {
        "seq": len(c.events) + 1,
        "hash": f"{len(c.events) + 1:064x}",
        "prev_hash": previous.ledger_head["hash"],
        "phase": phase,
        "actor": c.actor,
        "engine": c.engine,
        "investigation": "widgets",
        "status": status,
        "action": "reserve complete sparse acquisition" if phase == "reserve_sparse_acquisition" else "",
        "inputs": inputs,
        "outputs": result,
    }
    c.events.append(event)
    head = {"seq": len(c.events), "hash": event["hash"]}
    from dataclasses import replace

    if status == "ok" and phase != "reserve_sparse_acquisition":
        run.state = replace(
            previous,
            ledger_head=head,
            counters=counters.copy(),
            phase=phase,
            digests={**previous.digests, **result},
        )
    else:
        run.state = replace(previous, ledger_head=head, counters=counters.copy())
    return event


def test_acquisition_requires_reservation_even_if_event_says_success(opening):
    c = opening
    append_intake(c, "register_sources", "ok", c.counters, {"registry": "registry"})
    append_intake(c, "acquire_sources", "ok", c.counters, {"sources": "sources"})
    with pytest.raises(BettongError):
        stream_correction.require_opening(c.run, "decode_population")


def test_reservations_are_charged_again_after_failure(opening):
    c = opening
    append_intake(c, "register_sources", "ok", c.counters, {"registry": "registry"})
    first = dict(c.counters, objects=4, total_bytes=110)
    append_intake(c, "reserve_sparse_acquisition", "ok", first)
    append_intake(c, "acquire_sources", "failed", first)
    append_intake(c, "acquire_sources", "ok", first, {"sources": "sources"})
    with pytest.raises(BettongError):
        stream_correction.require_opening(c.run, "decode_population")
    c.events.pop()
    from dataclasses import replace

    c.run.state = replace(
        c.run.state,
        phase="register_sources",
        digests={**c.pins, "register_sources_charge": "charge-2", "registry": "registry"},
        ledger_head=c.run.ledger.head(),
    )
    second = dict(first, objects=6, total_bytes=210)
    append_intake(c, "reserve_sparse_acquisition", "ok", second)
    append_intake(c, "acquire_sources", "ok", second, {"sources": "sources"})
    stream_correction.require_opening(c.run, "decode_population")
    c.run.state.counters["objects"] = 4
    with pytest.raises(BettongError):
        stream_correction.require_opening(c.run, "decode_population")


@pytest.mark.parametrize("field", ["objects", "total_bytes"])
def test_reservation_marker_must_increase_both_charges(opening, field):
    c = opening
    append_intake(c, "register_sources", "ok", c.counters, {"registry": "registry"})
    counters = dict(c.counters, objects=4, total_bytes=110)
    counters[field] = c.counters[field]
    append_intake(c, "reserve_sparse_acquisition", "ok", counters)
    with pytest.raises(BettongError):
        stream_correction.require_opening(c.run, "acquire_sources")


def test_reservation_debits_and_saves_before_ledger_append(opening, monkeypatch):
    c, run = opening, opening.run
    run._judged_on = run.ledger.head()
    run.policy = SimpleNamespace(
        max_objects=100, max_total_bytes=1000, max_runtime_seconds=100, max_solver_calls=100
    )
    records = []
    run.store.put_asset = lambda asset: records.append(("asset", asset)) or "charge"
    monkeypatch.setattr(RunState, "save", lambda self, path: records.append(("save", asdict(self))))

    def append(ledger, contract, actor, phase, action, **kwargs):
        assert run._commit_pending
        assert kwargs["expected_head"] == c.event_head
        records.append(("append", kwargs))
        return {"seq": 3, "hash": "e" * 64}

    c.event_head = run._judged_on
    monkeypatch.setattr(pipeline, "_append", append)
    stream_correction.reserve_acquisition(run, 2, 100)
    assert [name for name, _ in records] == ["asset", "save", "append", "save"]
    assert records[0][1]["counters"] == dict(c.counters, objects=4, total_bytes=110)
    assert run.state.counters == run.usage.to_dict() == dict(c.counters, objects=4, total_bytes=110)
    assert run.state.phase == "open_correction" and run.state.digests == c.pins
    assert run._judged_on == run.state.ledger_head == {"seq": 3, "hash": "e" * 64}
    assert not run._commit_pending


def test_reservation_refuses_stale_head_before_writes(opening, monkeypatch):
    run = opening.run
    run._judged_on = {"seq": 2, "hash": "f" * 64}
    writes = []
    run.store.put_asset = lambda x: writes.append(x)
    monkeypatch.setattr(RunState, "save", lambda *a: writes.append("save"))
    with pytest.raises(BettongError):
        stream_correction.reserve_acquisition(run, 2, 100)
    assert not writes
    assert run.usage.to_dict() == opening.counters


def test_resume_reservation_keeps_phase_and_charged_counters(opening, monkeypatch):
    from bettong.ledger import Actor

    c, run = opening, opening.run
    run.actor = Actor(**c.actor)
    old = run.state
    c.assets["charge"] = asdict(old)
    event = {
        "seq": 3,
        "hash": "e" * 64,
        "prev_hash": c.event["hash"],
        "phase": "reserve_sparse_acquisition",
        "actor": c.actor,
        "status": "ok",
        "inputs": {"contract": old.contract_content_sha256, **old.digests},
        "outputs": {"reserve_sparse_acquisition_charge": "charge"},
    }
    c.events.append(event)
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda r: None)
    observed = []
    monkeypatch.setattr(stream_correction, "require_opening", lambda r, p: observed.append(r.state))
    monkeypatch.setattr(RunState, "save", lambda self, path: None)
    stream_correction.resume_phase(run, trusted_event=event["hash"])
    assert observed == [run.state]
    assert run.state.phase == old.phase and run.state.digests == old.digests
    assert run.state.counters == old.counters
    assert run.state.ledger_head == {"seq": 3, "hash": event["hash"]}
