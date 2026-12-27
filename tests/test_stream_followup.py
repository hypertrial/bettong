"""Corrected review suffix, tested against mocked trusted-terminal and storage boundaries."""

from contextlib import nullcontext
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from bettong import (
    pipeline,
    stream_correction,
    stream_followup,
    stream_kit,
    stream_plan,
    stream_promoted,
    stream_successor,
)
from bettong.errors import BettongError
from bettong.ledger import Actor, RunState
from bettong.policy import Usage


@pytest.fixture
def case(monkeypatch, tmp_path):
    actor = Actor(role="operator", agent_id="op", session_id="session")
    counters = Usage(objects=3, total_bytes=30, runtime_seconds=2).to_dict()
    contract = {"content_sha256": "a" * 64, "investigation": "widgets"}
    pins = {"supersedes": "b" * 64, "stream_history": "c" * 64}
    terminal = {
        "seq": 3,
        "hash": "d" * 64,
        "engine": "e" * 64,
        "outputs": {
            "stream_results": "1" * 64,
            "stream_transition": "2" * 64,
            "check_population_charge": "3" * 64,
        },
    }
    marker = "f" * 64
    known = {**pins, "results_started": marker, **terminal["outputs"]}
    events = [{"seq": 1, "hash": "4" * 64}, {"seq": 2, "hash": marker, "prev_hash": "5" * 64}, terminal]
    for event in events:
        event["actor"] = asdict(actor)
    trust = stream_promoted.Trust(
        stream_kit.Trust("8" * 64, "9" * 64, "a" * 64), pins["supersedes"], "6" * 64
    )
    prior = stream_correction.Request(trust, "7" * 64, tmp_path, "5" * 64, 150.0, lambda n: None)
    request = stream_followup.Request(prior, terminal["hash"], terminal["hash"])
    state = RunState(
        "widgets",
        contract["content_sha256"],
        "check_population",
        known,
        counters.copy(),
        {"seq": 3, "hash": terminal["hash"]},
    )
    assets = {
        pins["stream_history"]: {
            "predecessor": {
                "subject": {
                    "edition": trust.edition,
                    "promotion": trust.promotion,
                    "inventory": "7" * 64,
                    **asdict(trust.subject),
                }
            }
        },
        terminal["outputs"]["check_population_charge"]: {"counters": counters.copy()},
    }
    store = SimpleNamespace(
        require_writer=lambda: None,
        max_total_bytes=1000,
        get_pointer=lambda name: trust.edition if name == "stream_latest" else None,
        get_asset=lambda key: assets[key],
        check_asset=lambda pin: None,
    )
    ledger = SimpleNamespace(
        events=lambda: events,
        head=lambda: {"seq": len(events), "hash": events[-1]["hash"]},
        unchanged=lambda head: nullcontext(),
    )
    run = SimpleNamespace(
        store=store,
        ledger=ledger,
        state=state,
        contract=contract,
        actor=actor,
        usage=Usage.from_dict(counters),
        _commit_pending=False,
        state_path=None,
    )
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda r: None)
    monkeypatch.setattr(stream_plan, "delta_mode", lambda c: True)
    monkeypatch.setattr(stream_followup.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        stream_successor, "anchor", lambda *a: (contract, pins, marker, terminal["outputs"]["stream_results"])
    )
    return SimpleNamespace(
        run=run,
        request=request,
        events=events,
        assets=assets,
        pins=pins,
        terminal=terminal,
        actor=actor,
        counters=counters,
        known=known,
        trust=trust,
    )


def test_anchored_terminal_accepts_audit_only(case):
    stream_followup.require(case.run, case.request, "build_audit_report")
    with pytest.raises(BettongError):
        stream_followup.require(case.run, case.request, "qualify_investigation")


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "terminal",
        "pointer",
        "capacity",
        "contract",
        "marker_head",
        "promotion",
        "duplicate",
        "counter",
    ],
)
def test_terminal_binding_refuses_damage(case, fault):
    c, run, request = case, case.run, case.request
    if fault == "head":
        request = replace(request, head="0" * 64)
    elif fault == "terminal":
        request = replace(request, terminal="0" * 64)
    elif fault == "pointer":
        run.store.get_pointer = lambda name: "wrong" if name == "stream_latest" else None
    elif fault == "capacity":
        run.store.max_total_bytes = None
    elif fault == "contract":
        run.contract = {**run.contract, "content_sha256": "0" * 64}
    elif fault == "marker_head":
        c.events[1]["prev_hash"] = "0" * 64
    elif fault == "promotion":
        c.assets[c.pins["stream_history"]]["predecessor"]["subject"]["promotion"] = "0" * 64
    elif fault == "duplicate":
        c.events.insert(0, dict(c.terminal))
        run.state.ledger_head = run.ledger.head()
        request = replace(request, head=run.ledger.head()["hash"])
    else:
        run.state.counters["objects"] = 2
    with pytest.raises(BettongError):
        stream_followup.require(run, request, None)


def add_audit(c, status="ok"):
    state = c.run.state
    charged = dict(state.counters, objects=4, total_bytes=40)
    key = "8" * 64
    c.assets[key] = asdict(replace(state, counters=charged))
    outputs = {"build_audit_report_charge": key}
    if status == "ok":
        outputs["stream_audit"] = "9" * 64
    event = {
        "seq": 4,
        "hash": "a" * 64,
        "prev_hash": c.terminal["hash"],
        "phase": "build_audit_report",
        "status": status,
        "actor": asdict(c.actor),
        "engine": c.terminal["engine"],
        "investigation": "widgets",
        "inputs": {"contract": state.contract_content_sha256, **state.digests},
        "outputs": outputs,
    }
    c.events.append(event)
    state = replace(state, ledger_head={"seq": 4, "hash": event["hash"]}, counters=charged)
    if status == "ok":
        state = replace(state, phase="build_audit_report", digests={**state.digests, **outputs})
    c.run.state = state
    c.request = replace(c.request, head=event["hash"])
    return event


def test_failed_audit_retains_charge_and_retry_position(case):
    add_audit(case, "failed")
    stream_followup.require(case.run, case.request, "build_audit_report")
    case.run.state.counters["total_bytes"] = 30
    with pytest.raises(BettongError):
        stream_followup.require(case.run, case.request, "build_audit_report")


@pytest.mark.parametrize("fault", ["role", "mixed_inputs", "bad_charge", "missing_output"])
def test_audit_refuses_wrong_role_or_attempt_binding(case, fault):
    event = add_audit(case)
    if fault == "role":
        event["actor"]["role"] = "falsifier"
    elif fault == "mixed_inputs":
        event["inputs"]["stream_results"] = "0" * 64
    elif fault == "bad_charge":
        case.assets[event["outputs"]["build_audit_report_charge"]]["counters"]["objects"] = 2
    else:
        del event["outputs"]["stream_audit"]
    with pytest.raises(BettongError):
        stream_followup.require(case.run, case.request, None)


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_resume_exact_event_and_reject_duplicate(case, monkeypatch, status):
    old = case.run.state
    event = add_audit(case, status)
    recovered = case.run.state
    case.run.state = replace(old, counters=recovered.counters)
    case.run.usage = Usage.from_dict(recovered.counters)
    case.assets[event["outputs"]["build_audit_report_charge"]] = asdict(case.run.state)
    saves = []
    monkeypatch.setattr(RunState, "save", lambda self, path: saves.append(self))
    stream_followup.resume(case.run, case.request)
    assert case.run.state == recovered and saves == [recovered]
    with pytest.raises(BettongError):
        stream_followup.resume(case.run, case.request)
    assert saves == [recovered]


def test_resume_refuses_changed_checkpoint_without_writing(case, monkeypatch):
    old = case.run.state
    event = add_audit(case)
    case.run.state = old
    case.assets[event["outputs"]["build_audit_report_charge"]] = {"bad": True}
    saves = []
    monkeypatch.setattr(RunState, "save", lambda self, path: saves.append(self))
    with pytest.raises(BettongError):
        stream_followup.resume(case.run, case.request)
    assert case.run.state is old and not saves


@pytest.mark.parametrize("role", ["falsifier", "verifier", "scaffolder"])
@pytest.mark.parametrize("historical", [False, True])
def test_forbid_reusing_independent_session_as_operator(case, role, historical):
    case.events[0]["actor"] = asdict(Actor(role, "other", "reserved"))
    if historical:
        event = add_audit(case)
        event["actor"]["session_id"] = "reserved"
    else:
        case.run.actor = Actor("operator", "op", "reserved")
    with pytest.raises(BettongError):
        stream_followup.require(
            case.run, case.request, "qualify_investigation" if historical else "build_audit_report"
        )


def add_blocked_qualification(c):
    add_audit(c)
    state = c.run.state
    counters = dict(state.counters, objects=5, total_bytes=50)
    charge, review, receipt = "b" * 64, "c" * 64, "d" * 64
    c.assets[charge] = asdict(replace(state, counters=counters))
    c.assets[receipt] = {
        "schema": "bettong.hourly-corrected-qualification/1",
        "audit": state.digests["stream_audit"],
        "results": state.digests["stream_results"],
        "review": review,
        "contract": state.contract_content_sha256,
        "head": state.ledger_head.copy(),
        "failures": [{"code": "example_failed"}],
    }
    event = {
        "seq": 5,
        "hash": "e" * 64,
        "prev_hash": state.ledger_head["hash"],
        "phase": "qualify_investigation",
        "status": "blocked",
        "error": {"code": "not_qualified"},
        "actor": asdict(c.actor),
        "engine": c.terminal["engine"],
        "investigation": "widgets",
        "inputs": {"contract": state.contract_content_sha256, **state.digests},
        "outputs": {
            "qualify_investigation_charge": charge,
            "review": review,
            "stream_qualification": receipt,
        },
    }
    c.events.append(event)
    c.run.state = replace(state, ledger_head={"seq": 5, "hash": event["hash"]}, counters=counters)
    c.request = replace(c.request, head=event["hash"])
    return event, state


def test_blocked_qualification_remains_audited_and_retryable(case):
    add_blocked_qualification(case)
    stream_followup.require(case.run, case.request, "qualify_investigation")
    assert case.run.state.phase == "build_audit_report"
    assert "stream_qualification" not in case.run.state.digests


@pytest.mark.parametrize(
    "fault",
    ["review", "receipt", "audit", "results", "contract", "head", "failures", "schema", "error", "extra"],
)
def test_blocked_qualification_rejects_damaged_pair(case, fault):
    event, _ = add_blocked_qualification(case)
    report = case.assets[event["outputs"]["stream_qualification"]]
    if fault == "review":
        event["outputs"]["review"] = "0" * 64
    elif fault == "receipt":
        event["outputs"]["stream_qualification"] = "0" * 64
    elif fault == "failures":
        report["failures"] = []
    elif fault == "head":
        report["head"] = {"seq": 1, "hash": "0" * 64}
    elif fault == "error":
        event["error"]["code"] = "other"
    elif fault == "extra":
        event["outputs"]["extra"] = "0" * 64
    else:
        report[fault] = "0" * 64
    with pytest.raises(BettongError):
        stream_followup.require(case.run, case.request, None)


def test_resume_blocked_qualification_retains_audit_state(case, monkeypatch):
    event, before = add_blocked_qualification(case)
    charged = case.run.state.counters.copy()
    case.run.state = replace(before, counters=charged)
    case.run.usage = Usage.from_dict(charged)
    case.assets[event["outputs"]["qualify_investigation_charge"]] = asdict(case.run.state)
    saved = []
    monkeypatch.setattr(RunState, "save", lambda self, path: saved.append(self))
    stream_followup.resume(case.run, case.request)
    assert case.run.state.phase == "build_audit_report"
    assert case.run.state.digests == before.digests
    assert case.run.state.ledger_head == {"seq": 5, "hash": event["hash"]}
    assert saved == [case.run.state]
    stream_followup.require(case.run, case.request, "qualify_investigation")


def test_qualification_keeps_both_receipts_on_completed_failure(monkeypatch, tmp_path):
    from bettong.canonical import digest_of
    from bettong.errors import BlockedError

    review = [{"claim": "widget", "unit": "one"}]
    report = {
        "schema": "bettong.hourly-corrected-qualification/1",
        "review": digest_of(review),
        "failures": [{"code": "example_failed"}],
    }
    stored = {}

    def put(value):
        digest = digest_of(value)
        stored[digest] = value
        return digest

    run = SimpleNamespace(store=SimpleNamespace(put_asset=put), _kept={})
    monkeypatch.setattr(pipeline, "_stream_evaluate", lambda *a, **kw: (report, review, None))
    with pytest.raises(BlockedError) as exc:
        pipeline._stream_qualify(run, tmp_path / "golden")
    assert exc.value.code == "not_qualified"
    assert run._kept == {"review": digest_of(review), "stream_qualification": digest_of(report)}
    assert stored[run._kept["review"]] == review and stored[run._kept["stream_qualification"]] == report


def test_decorated_blocked_qualification_commits_receipts_and_charge(case, tmp_path, monkeypatch):
    from bettong.canonical import digest_of
    from bettong.errors import BlockedError
    from bettong.ledger import Ledger
    from bettong.store import Store

    add_audit(case)
    run = case.run
    run.contract.update(mode="frozen")
    run._opened_contract = run.contract
    run.policy = SimpleNamespace(max_runtime_seconds=1000)
    run.workers = SimpleNamespace(close=lambda: None)
    run.adapters = SimpleNamespace(checker=None)
    run.folder = tmp_path
    run.state_path = tmp_path / "state.json"
    run.ledger = Ledger(tmp_path / "ledger.jsonl")
    run.state = replace(run.state, ledger_head=None)
    run.usage = Usage.from_dict(run.state.counters)
    monkeypatch.setattr(stream_followup, "require", lambda *a: None)
    monkeypatch.setattr(stream_plan, "active", lambda _: True)
    monkeypatch.setattr(pipeline, "_has_example", lambda _: False)
    monkeypatch.setattr(pipeline, "_check_second_identity", lambda _: None)
    monkeypatch.setattr(pipeline, "_check_sources_on_disk", lambda *_: None)
    monkeypatch.setattr(pipeline, "_established", lambda *a: dict(run.state.digests))
    monkeypatch.setattr(pipeline, "_sensitive_phase", lambda *a: True)
    monkeypatch.setattr(pipeline, "check_checker", lambda *a: None)
    monkeypatch.setattr(pipeline.native, "active", lambda _: False)
    review = [{"claim": "widget", "unit": "one"}]
    report = {"review": digest_of(review), "failures": [{"code": "example_failed"}]}
    monkeypatch.setattr(pipeline, "_stream_evaluate", lambda *a, **kw: (report, review, None))
    with Store(tmp_path / "data") as store:
        run.store = store
        with pytest.raises(BlockedError, match="private") as exc:
            pipeline.qualify_investigation(run, golden_path=tmp_path / "golden", private_hourly=case.request)
        assert exc.value.code == "not_qualified"
        (event,) = run.ledger.events()
        assert event["status"] == "blocked"
        outputs = event["outputs"]
        assert outputs.keys() == {"review", "stream_qualification", "qualify_investigation_charge"}
        assert store.get_asset(outputs["review"]) == review
        assert store.get_asset(outputs["stream_qualification"]) == report
        assert store.get_asset(outputs["qualify_investigation_charge"])["counters"] == run.state.counters
        assert run.state.phase == "build_audit_report" and run.state.ledger_head == run.ledger.head()


def test_only_capacity_callback_oserrors_are_translated(case):
    def refuse(size):
        assert size == 123
        raise OSError("private path")

    req = replace(case.request, prior=replace(case.request.prior, reserve=refuse))
    with pytest.raises(BettongError) as exc:
        stream_followup.with_capacity(req).prior.reserve(123)
    assert exc.value.code == "store_cap_exceeded" and exc.value.retryable
    assert "private path" not in str(exc.value)
    with pytest.raises(AssertionError):
        stream_followup.with_capacity(req).prior.reserve(124)


def test_early_candidate_interrupt_binds_the_complete_qualification(case, tmp_path, monkeypatch):
    from bettong.ledger import Ledger
    from bettong.store import Store
    from bettong.stream_audit import retryable_candidate

    run = case.run
    run.contract.update(mode="frozen")
    run._opened_contract = run.contract
    run.policy = SimpleNamespace(max_runtime_seconds=1000)
    run.workers = SimpleNamespace(close=lambda: None)
    run.state_path = tmp_path / "state.json"
    run.ledger = Ledger(tmp_path / "ledger.jsonl")
    run.state = replace(run.state, phase="qualify_investigation", ledger_head=None)
    run.usage = Usage.from_dict(run.state.counters)
    qualified = {"review": "e" * 64, "stream_qualification": "f" * 64}
    monkeypatch.setattr(stream_followup, "require", lambda *a: None)
    monkeypatch.setattr(stream_plan, "active", lambda _: True)
    monkeypatch.setattr(pipeline, "_has_example", lambda _: True)
    monkeypatch.setattr(pipeline, "_established", lambda *a: qualified)
    monkeypatch.setattr(pipeline, "_sensitive_phase", lambda *a: True)
    monkeypatch.setattr(pipeline.native, "active", lambda _: False)

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "_pinned_example", interrupt)
    with Store(tmp_path / "data") as store:
        run.store = store
        with pytest.raises(KeyboardInterrupt):
            pipeline.build_publication_candidate(run, private_hourly=case.request)
        (event,) = run.ledger.events()
        assert event["inputs"] == {"contract": run.state.contract_content_sha256, **qualified}
        assert retryable_candidate(event, corrected=True)
        assert event["error"]["code"] == "interrupted"
        assert run.state.phase == "qualify_investigation"
        assert run.state.ledger_head == run.ledger.head()
