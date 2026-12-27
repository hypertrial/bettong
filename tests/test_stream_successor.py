"""Private successor preflight must reject before any decision work."""

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from bettong import pipeline, stream_correction, stream_plan
from bettong.errors import ValidationError


def test_stale_successor_is_refused_before_decisions_or_ledger_writes(monkeypatch):
    activity = []
    run = SimpleNamespace(
        store=SimpleNamespace(require_writer=lambda: activity.append("writer check")),
        ledger=SimpleNamespace(verify=lambda head: activity.append("ledger verify")),
        state=SimpleNamespace(ledger_head={"seq": 3, "hash": "a" * 64}),
        _commit_pending=False,
        _opened_contract={"mode": "frozen"},
    )
    monkeypatch.setattr(stream_plan, "active", lambda contract: True)
    monkeypatch.setattr(stream_plan, "delta_mode", lambda contract: True)

    def refuse(run, phase):
        activity.append(("preflight", phase))
        raise ValidationError("stale", code="stream_mismatch")

    monkeypatch.setattr(pipeline.stream_successor, "preflight", refuse)
    monkeypatch.setattr(pipeline, "_stream_check", lambda run: activity.append("decisions"))
    request = stream_correction.Request(None, "inventory", None, "head", 1.0, lambda n: None)
    with pytest.raises(ValidationError) as exc:
        pipeline.check_population(run, private_hourly=request)
    assert exc.value.code == "stream_mismatch"
    assert activity == ["writer check", "ledger verify", ("preflight", request)]


@pytest.mark.parametrize("stage", ["writer", "ledger"])
def test_writer_or_ledger_refusal_precedes_successor_and_decisions(monkeypatch, stage):
    activity = []

    def fail():
        raise ValidationError("refused", code="stream_mismatch")

    def writer():
        activity.append("writer")
        if stage == "writer":
            fail()

    def verify(head):
        activity.append("ledger")
        if stage == "ledger":
            fail()

    run = SimpleNamespace(
        store=SimpleNamespace(require_writer=writer),
        ledger=SimpleNamespace(verify=verify),
        state=SimpleNamespace(ledger_head={"seq": 3, "hash": "a" * 64}),
        _commit_pending=False,
        _opened_contract={"mode": "frozen"},
    )
    monkeypatch.setattr(stream_correction, "require_opening", lambda *args: activity.append("opening"))
    monkeypatch.setattr(pipeline, "_stream_check", lambda *args: activity.append("decisions"))
    with pytest.raises(ValidationError) as exc:
        pipeline.check_population(run, private_hourly=None)
    assert exc.value.code == "stream_mismatch"
    assert activity == (["writer"] if stage == "writer" else ["writer", "ledger"])


def test_marker_binds_all_ordered_intake_and_predecessor(monkeypatch):
    from bettong import stream_successor
    from bettong.canonical import digest_of

    monkeypatch.setattr(stream_plan, "delta_mode", lambda c: True)
    contract = {"content_sha256": "a" * 64}
    pins = {
        k: str(i) * 64
        for i, k in enumerate(("stream_history", "supersedes", "stream_selection", "stream_delta"), 1)
    }
    result = stream_successor.marker(contract, pins, "5" * 64, "6" * 64)
    assert result == {
        "successor": digest_of(
            {
                "schema": "bettong.hourly-successor/1",
                "contract": "a" * 64,
                "started": "5" * 64,
                "comparison": "6" * 64,
                "bindings": pins,
            }
        )
    }
    for key in pins:
        changed = {**pins, key: "f" * 64}
        assert stream_successor.marker(contract, changed, "5" * 64, "6" * 64) != result
    assert stream_successor.marker(contract, pins, "5" * 64, "7" * 64) != result
    with pytest.raises(ValidationError):
        stream_successor.marker(contract, {**pins, "stream_delta": "bad"}, "5" * 64, "6" * 64)


@pytest.fixture
def anchored(monkeypatch):
    from dataclasses import asdict

    from bettong import stream_decisions, stream_successor
    from bettong.ledger import RunState
    from bettong.policy import Usage

    monkeypatch.setattr(stream_plan, "delta_mode", lambda c: True)
    monkeypatch.setattr(stream_plan, "hourly_plan", lambda c: {"digest": "9" * 64})
    contract = {
        "content_sha256": "a" * 64,
        "investigation": "widgets",
        "example": {"sha256": "e" * 64},
        "extensions": {"x_native": {"binary": "b" * 64}},
    }
    monkeypatch.setattr(stream_successor, "contract_content_sha256", lambda c: c["content_sha256"])
    names = (
        "stream_inventory",
        "registry",
        "sources",
        "stream_edition",
        "stream_columns",
        "stream_frame",
        "stream_agreements",
        "example",
        "example_file",
        "second_reader_program",
        "register_sources_charge",
        "acquire_sources_charge",
        "decode_population_charge",
        "validate_population_charge",
        "compare_readers_charge",
        "correction_checkpoint",
        "stream_delta",
        "stream_selection",
        "stream_history",
        "supersedes",
    )
    pins = {name: f"{i:064x}" for i, name in enumerate(names, 1)}
    pins["example_file"] = contract["example"]["sha256"]
    actor = {"role": "operator", "agent_id": "operator", "session_id": "session"}
    comparison = {
        "phase": "compare_readers",
        "status": "ok",
        "hash": "c" * 64,
        "engine": "b" * 64,
        "inputs": {"contract": "a" * 64, **pins},
        "outputs": {},
    }
    started = "d" * 64
    start = {
        "phase": "results_started",
        "status": "ok",
        "hash": "f" * 64,
        "prev_hash": comparison["hash"],
        "engine": "b" * 64,
        "investigation": "widgets",
        "actor": actor,
        "inputs": {"contract": "a" * 64},
        "outputs": stream_decisions.marker_outputs(contract, pins, started, comparison["hash"]),
    }
    end = {
        "phase": "check_population",
        "status": "ok",
        "hash": "1" * 64,
        "prev_hash": start["hash"],
        "engine": "b" * 64,
        "investigation": "widgets",
        "actor": actor.copy(),
        "inputs": {"contract": "a" * 64, **pins, "results_started": start["hash"]},
        "outputs": {
            "stream_results": "2" * 64,
            "stream_transition": "3" * 64,
            "check_population_charge": "4" * 64,
        },
    }
    saved = asdict(
        RunState(
            "widgets", "a" * 64, "compare_readers", pins, Usage().to_dict(), {"seq": 2, "hash": start["hash"]}
        )
    )
    assets = {started: {"contract": contract, "sources": pins["sources"]}, "4" * 64: saved}
    checked = []
    store = SimpleNamespace(get_asset=lambda key: assets[key], check_asset=lambda key: checked.append(key))
    calls = []
    monkeypatch.setattr(stream_correction, "validate_intake", lambda *args: calls.append(args))
    return SimpleNamespace(
        store=store,
        events=[comparison, start, end],
        trusted={"seq": 3, "hash": end["hash"]},
        pins=pins,
        contract=contract,
        comparison=comparison,
        start=start,
        end=end,
        saved=saved,
        checked=checked,
        calls=calls,
    )


def test_anchor_revalidates_intake_and_returns_exact_terminal(anchored):
    from bettong import stream_successor

    c = anchored
    assert stream_successor.anchor(c.store, c.events, c.trusted) == (
        c.contract,
        c.pins,
        c.start["hash"],
        "2" * 64,
    )
    assert len(c.calls) == 1
    assert c.checked == [c.pins["registry"], c.pins["example"], "3" * 64]


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "sequence",
        "comparison",
        "start_actor",
        "end_actor",
        "prev",
        "start_input",
        "start_output",
        "end_input",
        "end_output",
        "checkpoint",
        "engine",
        "source",
        "duplicate_terminal",
    ],
)
def test_anchor_refuses_modified_history(anchored, fault):
    from bettong import stream_successor

    c = anchored
    if fault == "head":
        c.trusted["hash"] = "0" * 64
    elif fault == "sequence":
        c.trusted["seq"] = 2
    elif fault == "comparison":
        c.comparison["status"] = "failed"
    elif fault == "start_actor":
        c.start["actor"] = {"role": "verifier"}
    elif fault == "end_actor":
        c.end["actor"] = {"role": "operator", "session_id": "other"}
    elif fault == "prev":
        c.end["prev_hash"] = "0" * 64
    elif fault == "start_input":
        c.start["inputs"]["extra"] = "0" * 64
    elif fault == "start_output":
        c.start["outputs"]["successor"] = "0" * 64
    elif fault == "end_input":
        c.end["inputs"]["sources"] = "0" * 64
    elif fault == "end_output":
        c.end["outputs"]["extra"] = "0" * 64
    elif fault == "checkpoint":
        c.saved["counters"]["objects"] = -1
    elif fault == "engine":
        c.end["engine"] = "0" * 64
    elif fault == "source":
        c.comparison["inputs"]["sources"] = "0" * 64
    else:
        c.events.append(dict(c.end))
    with pytest.raises(ValidationError):
        stream_successor.anchor(c.store, c.events, c.trusted)


@pytest.fixture
def failed_pre_marker(monkeypatch):
    from contextlib import nullcontext
    from dataclasses import asdict

    from bettong.ledger import Actor, RunState
    from bettong.policy import Usage

    actor = Actor(role="operator", agent_id="operator", session_id="session")
    counters = Usage(objects=4, total_bytes=100, runtime_seconds=2).to_dict()
    state = RunState(
        "widgets", "a" * 64, "compare_readers", {"sources": "b" * 64}, counters, {"seq": 2, "hash": "c" * 64}
    )
    event = {
        "phase": "check_population",
        "status": "failed",
        "hash": "d" * 64,
        "prev_hash": "c" * 64,
        "actor": asdict(actor),
        "inputs": {"contract": "a" * 64},
        "outputs": {"check_population_charge": "charge"},
    }
    store = SimpleNamespace(
        require_writer=lambda: None, get_asset=lambda name: asdict(state), check_asset=lambda name: None
    )
    ledger = SimpleNamespace(events=lambda: [{}, {}, event], unchanged=lambda head: nullcontext())
    run = SimpleNamespace(
        store=store,
        ledger=ledger,
        state=state,
        usage=Usage.from_dict(counters),
        actor=actor,
        _commit_pending=False,
        state_path=None,
    )
    saves = []
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda run: None)
    monkeypatch.setattr(stream_correction, "require_opening", lambda run, phase: None)
    monkeypatch.setattr(RunState, "save", lambda self, path: saves.append(self))
    return SimpleNamespace(run=run, state=state, event=event, saves=saves)


def test_failed_pre_marker_recovery_keeps_comparison_and_charges(failed_pre_marker):
    c = failed_pre_marker
    stream_correction.resume_phase(c.run, trusted_event=c.event["hash"])
    assert c.run.state.phase == "compare_readers"
    assert c.run.state.digests == c.state.digests
    assert c.run.state.counters == c.state.counters
    assert c.run.state.ledger_head == {"seq": 3, "hash": c.event["hash"]}
    assert c.saves == [c.run.state]


@pytest.mark.parametrize("fault", ["success", "marker", "wrong_head", "actor", "checkpoint"])
def test_failed_pre_marker_recovery_refuses_ambiguous_events(failed_pre_marker, fault):
    c = failed_pre_marker
    if fault == "success":
        c.event["status"] = "ok"
    elif fault == "marker":
        c.event["inputs"]["results_started"] = "e" * 64
    elif fault == "wrong_head":
        c.event["prev_hash"] = "e" * 64
    elif fault == "actor":
        c.event["actor"]["session_id"] = "other"
    else:
        c.run.store.get_asset = lambda name: {**asdict(c.state), "counters": {}}
    with pytest.raises(ValidationError):
        stream_correction.resume_phase(c.run, trusted_event=c.event["hash"])
    assert c.run.state is c.state
    assert not c.saves


@pytest.fixture
def terminal_recovery(anchored, monkeypatch, tmp_path):
    from contextlib import nullcontext

    from bettong import stream_successor
    from bettong.ledger import Actor, RunState
    from bettong.policy import Usage

    c = anchored
    counters = Usage().to_dict()
    state = RunState(
        "widgets", "a" * 64, "compare_readers", c.pins.copy(), counters, {"seq": 2, "hash": c.start["hash"]}
    )
    actor = Actor(**c.end["actor"])
    c.store.require_writer = lambda: None
    c.store.max_total_bytes = 1000
    c.store.get_pointer = lambda name: "edition" if name == "stream_latest" else None
    c.store.root = tmp_path / "store"
    c.store.root.mkdir()
    ledger = SimpleNamespace(events=lambda: c.events, unchanged=lambda head: nullcontext())
    run = SimpleNamespace(
        store=c.store,
        contract=c.contract,
        state=state,
        usage=Usage.from_dict(counters),
        actor=actor,
        ledger=ledger,
        _commit_pending=False,
        workers=SimpleNamespace(count=2),
        state_path=None,
    )
    request = stream_correction.Request(
        SimpleNamespace(edition="edition"), "inventory", tmp_path, "head", 9999.0, lambda n: None
    )
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda run: None)
    monkeypatch.setattr(pipeline, "_time_left", lambda run: 60)
    monkeypatch.setattr(pipeline, "_charge_runtime", lambda run: None)
    monkeypatch.setattr(stream_successor.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(stream_successor, "Store", lambda *a, **kw: nullcontext(c.store))
    calls, saves = [], []
    monkeypatch.setattr(
        stream_successor, "recompute", lambda *a, **kw: calls.append((a, kw)) or {"recomputed": 200}
    )
    monkeypatch.setattr(RunState, "save", lambda self, path: saves.append(self))
    return SimpleNamespace(c=c, run=run, request=request, state=state, calls=calls, saves=saves)


def test_resume_terminal_recomputes_before_saving_success(terminal_recovery):
    from bettong import stream_successor

    c = terminal_recovery
    assert stream_successor.resume_terminal(c.run, c.request, trusted_event=c.c.end["hash"]) == {
        "recomputed": 200
    }
    assert len(c.calls) == 1
    assert c.run.state.phase == "check_population"
    assert c.run.state.ledger_head == {"seq": 3, "hash": c.c.end["hash"]}
    assert c.run.state.digests == {**c.c.pins, "results_started": c.c.start["hash"], **c.c.end["outputs"]}
    assert len(c.saves) == 2 and not c.run._commit_pending


@pytest.mark.parametrize("fault", ["head", "actor", "checkpoint", "duplicate", "trusted", "counter_rollback"])
def test_resume_terminal_refuses_before_recompute_or_save(terminal_recovery, fault):
    from bettong import stream_successor

    c = terminal_recovery
    trusted = c.c.end["hash"]
    if fault == "head":
        c.run.state.ledger_head["hash"] = "0" * 64
    elif fault == "actor":
        c.c.end["actor"]["session_id"] = "other"
    elif fault == "checkpoint":
        c.c.saved["digests"]["sources"] = "0" * 64
    elif fault == "duplicate":
        c.c.events.append(dict(c.c.end))
    elif fault == "trusted":
        trusted = "0" * 64
    else:
        c.run.state.counters["objects"] = 1
    with pytest.raises(ValidationError):
        stream_successor.resume_terminal(c.run, c.request, trusted_event=trusted)
    assert not c.calls and not c.saves


def test_resume_terminal_recompute_failure_does_not_advance_phase(terminal_recovery, monkeypatch):
    from bettong import stream_successor

    c = terminal_recovery

    def fail(*args, **kwargs):
        raise ValidationError("failed recomputation", code="stream_mismatch")

    monkeypatch.setattr(stream_successor, "recompute", fail)
    with pytest.raises(ValidationError):
        stream_successor.resume_terminal(c.run, c.request, trusted_event=c.c.end["hash"])
    assert c.run.state.phase == "compare_readers"
    assert c.run.state.ledger_head == c.state.ledger_head
    assert len(c.saves) == 1
    assert c.run._commit_pending
