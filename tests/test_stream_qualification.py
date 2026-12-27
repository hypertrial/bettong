"""Qualification must bind a successful audit and fail closed on gate errors."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import pipeline, stream_audit
from bettong.canonical import digest_of
from bettong.errors import BlockedError, ValidationError

ORIGINAL_PROJECTION = pipeline._stream_projection


def event(phase, status="ok"):
    return {"phase": phase, "status": status}


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ([], False),
        ([event("build_audit_report")], True),
        ([event("build_audit_report", "failed")], False),
        ([event("build_audit_report", "failed"), event("build_audit_report")], True),
        ([event("build_audit_report"), event("build_audit_report", "failed")], False),
        ([event("build_audit_report"), event("qualify_investigation", "failed")], True),
        (
            [
                event("build_audit_report"),
                event("qualify_investigation"),
                event("qualify_investigation", "failed"),
            ],
            True,
        ),
        ([event("build_audit_report"), event("unrelated")], False),
        ([event("qualify_investigation")], False),
        ([event("unrelated"), event("build_audit_report")], False),
    ],
)
def test_qualification_suffix(suffix, expected):
    events = [event("check_population"), *suffix]
    before = deepcopy(events)
    assert stream_audit.qualification_suffix(events, 1) is expected
    assert events == before


@pytest.fixture
def qualification(tmp_path, monkeypatch):
    report = {
        "schema": "bettong.hourly-first-audit/1",
        "verdict_totals": {"UNSAT": 2},
        "frame": {"window": "2023"},
        "inputs": {"stream_results": "results-pin"},
        "counts": {"processed": 8},
        "failures": [],
    }
    receipt = digest_of(report)
    audit = {
        "phase": "build_audit_report",
        "status": "ok",
        "seq": 4,
        "hash": "audit-head",
        "outputs": {"stream_audit": receipt},
    }
    events = [audit]

    class Store:
        root = tmp_path / "store"

        def __init__(self):
            self.reserved = []
            self.assets = {receipt: deepcopy(report)}
            self.writes = []

        def _reserve(self, amount):
            self.reserved.append(amount)

        def get_asset(self, key):
            return self.assets[key]

        def put_asset(self, value):
            self.writes.append(deepcopy(value))
            return digest_of(value)

    store = Store()
    run = SimpleNamespace(
        contract={"extensions": {"x_stream_truth": {}}},
        state=SimpleNamespace(digests={"stream_audit": receipt}, contract_content_sha256="contract-pin"),
        ledger=SimpleNamespace(events=lambda: events),
        _judged_on={"seq": 4, "hash": "audit-head"},
        store=store,
        policy={},
        _kept={},
    )
    entries = [{"entry": "review-entry"}]
    calls = []

    class Selection:
        def __init__(self, contract, path, expected, deadline):
            calls.append((contract, path, expected, deadline))
            self.expected = expected
            self.closed = False

        def entries(self):
            return entries

        def close(self):
            self.closed = True
            calls.append("closed")

    monkeypatch.setattr(pipeline, "_proofs", lambda run, name: iter([audit]))
    monkeypatch.setattr(pipeline, "_load", lambda run, name: deepcopy(report))
    monkeypatch.setattr(pipeline, "_regression_checks", lambda run, path: ({"golden": "passed"}, None, None))
    monkeypatch.setattr(pipeline, "_time_left", lambda run: 30)
    monkeypatch.setattr(pipeline.stream_selection, "Selection", Selection)
    monkeypatch.setattr(
        pipeline,
        "_stream_projection",
        lambda run, window, selection, reviewing=False, verification=None, request=None: (
            deepcopy(report) if verification is None and request is None else None
        ),
    )
    monkeypatch.setattr(pipeline, "_publication_policy", lambda contract, policy: (True, []))
    monkeypatch.setattr(pipeline, "_regression_failures", lambda results, contract: [])
    return SimpleNamespace(
        run=run,
        report=report,
        receipt=receipt,
        audit=audit,
        events=events,
        store=store,
        calls=calls,
        entries=entries,
    )


def test_receipt_binds_audit_results_head_and_review(qualification):
    q = qualification
    result = pipeline._stream_qualify(q.run, Path("golden"))
    assert result.phase == "qualify_investigation"
    assert result.data["audit"] == q.receipt
    assert result.data["results"] == "results-pin"
    assert result.data["head"] == q.run._judged_on
    assert result.data["review"] == digest_of(q.entries)
    assert result.data["replay"] == 8 and result.data["failures"] == []
    assert q.store.reserved == [pipeline.stream_selection.scratch_bytes(2)]
    assert q.calls[0][2] == 2 and q.calls[-1] == "closed"
    assert q.run._kept == result.outputs


@pytest.mark.parametrize(
    "fault",
    [
        "missing_extension",
        "no_prior",
        "no_head",
        "stale_audit",
        "wrong_output",
        "wrong_schema",
        "audit_mismatch",
        "asset_substitution",
    ],
)
def test_qualification_refuses_missing_or_changed_bindings(qualification, monkeypatch, fault):
    q = qualification
    if fault == "missing_extension":
        q.run.contract["extensions"].clear()
    elif fault == "no_prior":
        monkeypatch.setattr(pipeline, "_proofs", lambda *args: iter(()))
    elif fault == "no_head":
        q.run._judged_on = None
    elif fault == "stale_audit":
        q.events.append({**q.audit, "seq": 5, "hash": "new-head"})
    elif fault == "wrong_output":
        q.audit["outputs"] = {"stream_audit": "different"}
    elif fault == "wrong_schema":
        q.report["schema"] = "other"
    elif fault == "audit_mismatch":
        monkeypatch.setattr(
            pipeline, "_stream_projection", lambda *args, **kwargs: {**q.report, "counts": {"processed": 7}}
        )
    elif fault == "asset_substitution":
        q.store.assets[q.receipt] = {**q.report, "frame": {"window": "other"}}
    with pytest.raises(ValidationError) as error:
        pipeline._stream_qualify(q.run, Path("golden"))
    assert error.value.code == {
        "missing_extension": "native_unsupported",
        "audit_mismatch": "audit_mismatch",
    }.get(fault, "native_mismatch")
    assert q.run._kept == {}
    assert q.store.writes == []


@pytest.mark.parametrize("gate", ["policy", "audit", "golden"])
def test_failures_cannot_qualify_even_if_replay_succeeds(qualification, monkeypatch, gate):
    q = qualification
    failure = {"code": "failed-check"}
    if gate == "policy":
        monkeypatch.setattr(pipeline, "_publication_policy", lambda *args: (True, [failure]))
    elif gate == "audit":
        # Keep the signed audit and its digest internally consistent.
        q.report["failures"] = [failure]
        receipt = digest_of(q.report)
        q.run.state.digests["stream_audit"] = receipt
        q.audit["outputs"] = {"stream_audit": receipt}
        q.store.assets[receipt] = deepcopy(q.report)
    else:
        monkeypatch.setattr(pipeline, "_regression_failures", lambda *args: [failure])
    with pytest.raises(BlockedError) as error:
        pipeline._stream_qualify(q.run, Path("golden"))
    assert error.value.code == "not_qualified"
    assert q.store.writes[-1]["failures"] == [failure]


def test_reservation_failure_prevents_review_and_writes(qualification, monkeypatch):
    q = qualification

    def fail(amount):
        raise BlockedError("capacity", code="budget_exceeded", next_action="free capacity")

    monkeypatch.setattr(q.store, "_reserve", fail)
    with pytest.raises(BlockedError):
        pipeline._stream_qualify(q.run, Path("golden"))
    assert not q.calls and not q.store.writes and not q.run._kept


def test_missing_audit_pin_cannot_create_qualification(qualification):
    q = qualification
    del q.run.state.digests["stream_audit"]
    with pytest.raises(ValidationError) as error:
        pipeline._stream_qualify(q.run, Path("golden"))
    assert error.value.code == "audit_mismatch"
    assert not q.store.writes and not q.run._kept


def test_review_index_failure_blocks_and_does_not_write(qualification, monkeypatch):
    import sqlite3

    q = qualification

    def failed_index(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(pipeline.stream_selection, "Selection", failed_index)
    with pytest.raises(BlockedError) as error:
        pipeline._stream_qualify(q.run, Path("golden"))
    assert error.value.code == "not_qualified"
    assert not q.store.writes and not q.run._kept


def test_projection_rejects_event_after_audit_before_opening_sources(qualification, monkeypatch):
    q = qualification
    q.run.folder = Path("/not-used")
    terminal = {"seq": 1, "hash": "results-head"}
    q.events[:] = [event("check_population"), event("build_audit_report"), event("unrelated")]
    monkeypatch.setattr(pipeline, "_proofs", lambda *args: iter([terminal]))
    opened = []
    monkeypatch.setattr(pipeline, "_check_sources_on_disk", lambda *args: opened.append(True))
    selection = SimpleNamespace(expected=2)
    with pytest.raises(ValidationError):
        ORIGINAL_PROJECTION(q.run, "2023", selection=selection)
    assert not opened


@pytest.mark.parametrize("fault", ["none", "contract", "input", "reader_change"])
def test_projection_rechecks_contract_inputs_and_reader_identity(qualification, monkeypatch, fault):
    q = qualification
    q.run.folder = Path("/not-used")
    q.run.workers = SimpleNamespace(count=2)
    q.run.state.digests["stream_results"] = "results-pin"
    q.events[:] = [event("check_population"), event("build_audit_report")]
    terminal = {"seq": 1, "hash": "results-head"}
    monkeypatch.setattr(pipeline, "_proofs", lambda *args: iter([terminal]))
    checked_sources = []
    monkeypatch.setattr(pipeline, "_check_sources_on_disk", lambda *args: checked_sources.append(True))
    calls = []

    def validate(*args):
        calls.append(True)
        return "changed" if fault == "reader_change" and len(calls) > 1 else "reader-pin"

    monkeypatch.setattr(pipeline.stream_readers, "validate", validate)
    monkeypatch.setattr(pipeline, "_worked_facts", lambda run: {"example": True})
    monkeypatch.setattr(pipeline, "_needs_verdicts", lambda run: False)
    monkeypatch.setattr(pipeline, "_restrictions", lambda run: [])
    monkeypatch.setattr(stream_audit, "admit", lambda *args, **kwargs: 2)

    class Reader:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(pipeline, "Store", Reader)
    report = {
        "contract_content_sha256": "other" if fault == "contract" else "contract-pin",
        "inputs": {"stream_results": "other" if fault == "input" else "results-pin"},
    }
    monkeypatch.setattr(stream_audit, "build", lambda *args, **kwargs: report)
    if fault == "none":
        assert (
            ORIGINAL_PROJECTION(q.run, "2023", selection=SimpleNamespace(expected=2, part=lambda *args: None))
            == report
        )
        assert len(checked_sources) == 2 and len(calls) == 2
    else:
        with pytest.raises(ValidationError):
            ORIGINAL_PROJECTION(q.run, "2023", selection=SimpleNamespace(expected=2, part=lambda *args: None))


@pytest.mark.parametrize(
    "wider",
    [
        None,
        {"result": "undecided", "reason": "timeout", "certificate": None},
        {"result": "fits", "certificate": None},
    ],
)
def test_ordinary_contradiction_cannot_hide_missing_wider_proof(wider):
    from bettong.canonical import canonical_json_bytes
    from bettong.stream_lean import regression_coverage

    def record(outer):
        reading = {"id": "kept-hours", "result": "fails", "certificate": {"test": True}, "wider": outer}
        payload = canonical_json_bytes({"verdict": "UNSAT", "readings": [reading]}).decode()
        return {"verdict": "UNSAT", "derivation": {"payload": payload}}

    complete = record({"result": "fits", "certificate": {"test": True}})
    assert regression_coverage([complete]) == {"cases": 1, "ordinary": 1, "wider": 1}
    with pytest.raises(ValidationError) as error:
        regression_coverage([complete, record(wider)])
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize(("cap", "expected"), [(1, 0), (2, 1), (3, 1), (4, 2)])
def test_hourly_regression_charges_ordinary_and_wider_before_each_checker(
    tmp_path, monkeypatch, cap, expected
):
    from dataclasses import replace

    from lab import Lab

    from bettong.canonical import canonical_json_bytes
    from bettong.errors import PolicyDeniedError
    from bettong.ledger import RunState

    reading = {
        "id": "kept-hours",
        "result": "fails",
        "certificate": {"test": True},
        "wider": {"result": "fits", "certificate": {"test": True}},
    }
    payload = canonical_json_bytes({"verdict": "UNSAT", "readings": [reading]}).decode()
    records = [{"verdict": "UNSAT", "derivation": {"payload": payload}}]
    with Lab(tmp_path).open() as run:
        run.policy = replace(run.policy, max_solver_calls=cap)
        run.contract["extensions"] = {"x_native": {"checker": "a" * 64}}
        monkeypatch.setattr(pipeline.stream_plan, "active", lambda _: True)
        monkeypatch.setattr(pipeline.native, "binding", lambda _: SimpleNamespace(path=tmp_path / "engine"))
        monkeypatch.setattr(pipeline, "check_program", lambda *a: None)
        monkeypatch.setattr(pipeline, "_time_left", lambda _: 100)
        under = SimpleNamespace(second=True, _replace=lambda **kwargs: SimpleNamespace(**kwargs))
        calls = []

        def ask(*args):
            calls.append(RunState.load(run.state_path).counters["solver_calls"])
            return {}

        monkeypatch.setattr(pipeline, "ask_second", ask)
        if cap < 4:
            with pytest.raises(PolicyDeniedError) as err:
                pipeline._check_certificates(run, under, records, "golden")
            assert err.value.code == "budget_exceeded"
        else:
            pipeline._check_certificates(run, under, records, "golden")
        assert calls == [2, 4][:expected] and run.usage.solver_calls == 2 * expected
