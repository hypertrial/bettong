"""Failed correction promotion charges must survive and bind recovery exactly."""

from contextlib import contextmanager
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from bettong import stream_replacement as replacement
from bettong.errors import BettongError
from bettong.ledger import Actor, RunState
from bettong.policy import Policy, Usage


@pytest.fixture
def scenario(monkeypatch):
    def h(n):
        return f"{n:064x}"

    actor = Actor("operator", "operator", "session")
    counters = Usage(total_bytes=10, objects=1, runtime_seconds=5, solver_calls=2).to_dict()
    verified = {
        "seq": 1,
        "hash": h(1),
        "inputs": {"contract": h(11), "claim": h(12)},
        "outputs": {"attest_publication_charge": h(13)},
        "engine": {"version": "one"},
        "investigation": "widgets",
        "actor": {"role": "verifier", "agent_id": "v", "session_id": "v"},
    }
    inputs = {**verified["inputs"], **verified["outputs"]}
    state = RunState(
        "widgets",
        h(11),
        "attest_publication",
        {k: v for k, v in inputs.items() if k != "contract"},
        counters,
        {"seq": 1, "hash": h(1)},
    )
    assets = {h(13): {"counters": counters.copy()}, h(14): asdict(state)}
    event = {
        "seq": 2,
        "hash": h(2),
        "prev_hash": h(1),
        "phase": "promote_publication",
        "status": "failed",
        "actor": asdict(actor),
        "engine": verified["engine"].copy(),
        "investigation": "widgets",
        "inputs": {**inputs, "paired_inventory": h(21)},
        "outputs": {"promote_publication_charge": h(14)},
        "error": {"code": "write_failed"},
    }
    events = [verified, event]
    policy = Policy((), 100, 10, 100, 10, True, True, ())
    store = SimpleNamespace(get_asset=assets.__getitem__, require_writer=lambda: None)

    @contextmanager
    def unchanged(head):
        assert head == {"seq": len(events), "hash": events[-1]["hash"]}
        yield

    run = SimpleNamespace(
        store=store,
        ledger=SimpleNamespace(events=lambda: events, unchanged=unchanged),
        actor=actor,
        state=state,
        state_path="unused",
        _commit_pending=False,
    )
    request = SimpleNamespace(head=h(1))
    saved = []
    monkeypatch.setattr(RunState, "save", lambda self, path: saved.append(asdict(self)))
    return SimpleNamespace(
        h=h,
        actor=actor,
        counters=counters,
        verified=verified,
        event=event,
        events=events,
        policy=policy,
        store=store,
        assets=assets,
        run=run,
        request=request,
        saved=saved,
    )


def test_failed_then_committed_charge_checkpoints(scenario):
    c = scenario
    counters = {**c.counters, "runtime_seconds": 7}
    checkpoint = RunState(
        "widgets", c.h(11), "attest_publication", c.run.state.digests, counters, {"seq": 2, "hash": c.h(2)}
    )
    c.assets[c.h(15)] = asdict(checkpoint)
    c.events.append(
        {
            **c.event,
            "seq": 3,
            "hash": c.h(3),
            "prev_hash": c.h(2),
            "status": "ok",
            "action": "prepare private hourly replacement",
            "error": None,
            "outputs": {
                "delivery_checkpoint": c.h(15),
                "edition": c.h(16),
                "claim": c.h(12),
                "destination": c.h(17),
            },
        }
    )
    result = replacement._charges(c.store, c.events, c.verified, c.policy, inventory=c.h(21), committed=True)
    assert result.counters == counters
    assert result.ledger_head == {"seq": 2, "hash": c.h(2)}


@pytest.mark.parametrize("fault", ["actor", "engine", "inputs", "mismatch", "checkpoint", "counters"])
def test_invalid_charged_suffix_is_refused(scenario, fault):
    c = scenario
    if fault == "actor":
        c.event["actor"] = {"role": "verifier", "agent_id": "v", "session_id": "v"}
    elif fault == "engine":
        c.event["engine"] = {"version": "other"}
    elif fault == "inputs":
        c.event["inputs"]["claim"] = c.h(99)
    elif fault == "mismatch":
        c.event["error"]["code"] = "stream_mismatch"
    elif fault == "checkpoint":
        c.assets[c.h(14)]["ledger_head"]["hash"] = c.h(99)
    else:
        c.assets[c.h(14)]["counters"]["objects"] += 1
    with pytest.raises(BettongError):
        replacement._charges(c.store, c.events, c.verified, c.policy, inventory=c.h(21), committed=False)


def test_resume_failure_advances_once_without_charging_again(scenario, monkeypatch):
    c = scenario

    # The real preflight rechecks the entire charged suffix with the new head.
    def check(run, request):
        assert request.head == c.event["hash"]
        assert (
            replacement._charges(c.store, c.events, c.verified, c.policy, inventory=c.h(21), committed=False)
            == run.state
        )

    monkeypatch.setattr(replacement, "preflight", check)
    # Request is a dataclass because recovery replaces its head.
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Request:
        head: str

    request = Request(c.h(1))
    replacement.resume_failure(c.run, request, trusted_event=c.h(2))
    assert c.run.state.counters == c.counters
    assert c.run.state.ledger_head == {"seq": 2, "hash": c.h(2)}
    assert len(c.saved) == 1
    with pytest.raises(BettongError):
        replacement.resume_failure(c.run, request, trusted_event=c.h(2))
    assert len(c.saved) == 1


def test_resume_failure_rolls_back_when_preflight_rejects(scenario, monkeypatch):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Request:
        head: str

    c = scenario
    old = c.run.state

    def reject(*args):
        raise ValueError("invalid")

    monkeypatch.setattr(replacement, "preflight", reject)
    with pytest.raises(BettongError):
        replacement.resume_failure(c.run, Request(c.h(1)), trusted_event=c.h(2))
    assert c.run.state is old
    assert not c.saved


@pytest.mark.parametrize("fault", ["actor", "engine", "inputs", "mismatch", "checkpoint"])
def test_invalid_resume_never_advances_state(scenario, monkeypatch, fault):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Request:
        head: str

    c = scenario
    old = c.run.state
    if fault == "actor":
        c.event["actor"]["agent_id"] = "another"
    elif fault == "engine":
        c.event["engine"] = {"version": "substituted"}
    elif fault == "inputs":
        c.event["inputs"]["claim"] = c.h(99)
    elif fault == "mismatch":
        c.event["error"]["code"] = "stream_mismatch"
    else:
        c.assets[c.h(14)]["ledger_head"]["hash"] = c.h(99)

    def check(run, request):
        replacement._charges(c.store, c.events, c.verified, c.policy, inventory=c.h(21), committed=False)

    monkeypatch.setattr(replacement, "preflight", check)
    with pytest.raises(BettongError):
        replacement.resume_failure(c.run, Request(c.h(1)), trusted_event=c.h(2))
    assert c.run.state is old
    assert not c.saved


def test_stale_operator_inventory_cannot_consume_a_retry(scenario):
    c = scenario
    c.event["error"]["code"] = "stream_delivery_preflight"
    with pytest.raises(BettongError):
        replacement._charges(c.store, c.events, c.verified, c.policy, inventory=c.h(99), committed=False)
    recovered = replacement._charges(
        c.store, c.events, c.verified, c.policy, inventory=c.h(21), committed=False
    )
    assert recovered.ledger_head == {"seq": 2, "hash": c.h(2)}
