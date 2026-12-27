"""History projection tests; replay and contract admission are mocked boundaries."""

from types import SimpleNamespace

import pytest

from bettong import stream_history
from bettong.canonical import digest_of
from bettong.errors import ValidationError


@pytest.fixture
def replay_case(monkeypatch, tmp_path):
    contract = {
        "investigation": "widgets",
        "content_sha256": "contract-digest",
        "version": 1,
        "regression": {"expected": {}},
        "solver": {"timeout_seconds": 10},
    }
    marker = {"phase": "results_started", "status": "ok", "hash": "marker"}
    terminal = {"phase": "check_population", "seq": 2, "hash": "terminal"}
    events = [marker, terminal, {"phase": "promote", "hash": "head"}]
    inputs = SimpleNamespace(
        contract=contract,
        pins={"results_started": "marker"},
        terminal=terminal,
        audit={"counts": {"expected": 2}, "restrictions": {"private": True}},
    )
    checked = SimpleNamespace(
        inputs=inputs,
        events=events,
        edition={
            "claim": {"supersedes": None, "results": "results-root", "reviews": {"root": "review-root"}},
            "bindings": {"columns": "columns-root"},
        },
    )
    report = {
        key: f"{key}-digest"
        for key in ("claim", "candidate", "verification", "edition", "promotion", "inventory", "engine")
    }
    report.update(unproven=0, recomputed=2)
    ledger = SimpleNamespace(events=lambda: events.copy())
    calls = []

    def replay(*args, **kwargs):
        calls.append((args, kwargs))
        return report, checked

    monkeypatch.setattr(stream_history.stream_promoted, "_replay", replay)
    monkeypatch.setattr(stream_history, "validate_contract", lambda contract: None)
    monkeypatch.setattr(stream_history.stream_plan, "hourly_plan", lambda contract: None)
    monkeypatch.setattr(stream_history, "reading_bases", lambda contract: {"mean": {"r": "basis"}})
    monkeypatch.setattr(stream_history, "reading_fields", lambda contract, claim: {"hourly": {"z", "a"}})
    monkeypatch.setattr(stream_history.time, "monotonic", lambda: 10.0)

    def run():
        return stream_history.replay_predecessor(
            "store",
            ledger,
            "trust",
            tmp_path,
            inventory="inventory",
            delivery=None,
            workers=2,
            deadline=11.0,
            reserve=reserve,
        )

    def reserve(size):
        raise AssertionError(f"unexpected direct reservation: {size}")

    return SimpleNamespace(
        run=run,
        report=report,
        checked=checked,
        ledger=ledger,
        events=events,
        contract=contract,
        calls=calls,
        reserve=reserve,
        path=tmp_path,
    )


def test_replay_projects_the_checked_exposure_and_forwards_replay_inputs(replay_case):
    c = replay_case
    result = c.run()
    assert c.calls == [
        (
            ("store", c.ledger, "trust", c.path),
            {
                "inventory": "inventory",
                "delivery": None,
                "archived": False,
                "workers": 2,
                "deadline": 11.0,
                "reserve": c.reserve,
            },
        )
    ]
    assert result == {
        "replay": c.report,
        "exposure": {
            "schema": "bettong.hourly-exposure/1",
            "investigation": "widgets",
            "contract": "contract-digest",
            "version": 1,
            "head": {"seq": 3, "hash": "head"},
            "marker": "marker",
            "terminal": c.checked.inputs.terminal,
            "subject": {
                key: c.report[key]
                for key in (
                    "claim",
                    "candidate",
                    "verification",
                    "edition",
                    "promotion",
                    "inventory",
                    "engine",
                )
            },
            "bindings": {"columns": "columns-root"},
            "results": "results-root",
            "golden": digest_of({"expected": {}}),
            "reviews": digest_of({"root": "review-root"}),
            "restrictions": {"private": True},
            "basis": {"bases": {"mean": {"r": "basis"}}, "timeout": 10},
            "fields": {"mean": {"hourly": ["a", "z"]}},
        },
    }


@pytest.mark.parametrize(
    "fault",
    [
        "extra_marker",
        "open_correction",
        "wrong_marker",
        "wrong_status",
        "superseded",
        "unproven",
        "incomplete",
        "zero",
        "stale_ledger",
        "deadline",
        "missing_report_field",
    ],
)
def test_replay_refuses_incomplete_or_changed_history(replay_case, monkeypatch, fault):
    c = replay_case
    if fault == "extra_marker":
        c.events.append({"phase": "results_started", "hash": "other"})
    elif fault == "open_correction":
        c.events.append({"phase": "open_correction", "hash": "other"})
    elif fault == "wrong_marker":
        c.checked.inputs.pins["results_started"] = "other"
    elif fault == "wrong_status":
        c.events[0]["status"] = "failed"
    elif fault == "superseded":
        c.checked.edition["claim"]["supersedes"] = "earlier"
    elif fault == "unproven":
        c.report["unproven"] = 1
    elif fault == "incomplete":
        c.report["recomputed"] = 1
    elif fault == "zero":
        c.report["recomputed"] = c.checked.inputs.audit["counts"]["expected"] = 0
    elif fault == "stale_ledger":
        c.ledger.events = lambda: [*c.events, {"phase": "extra", "hash": "new"}]
    elif fault == "deadline":
        monkeypatch.setattr(stream_history.time, "monotonic", lambda: 11.0)
    else:
        del c.report["candidate"]
    with pytest.raises(ValidationError) as exc:
        c.run()
    assert exc.value.code == "stream_mismatch"


def test_common_marks_uses_prior_timeout_and_rejects_inapplicable_contracts(monkeypatch):
    # Admission and basis extraction are isolated here; matching itself is real.
    monkeypatch.setattr(stream_history, "validate_contract", lambda contract: None)
    monkeypatch.setattr(stream_history.stream_plan, "hourly_plan", lambda contract: None)
    monkeypatch.setattr(stream_history, "reading_bases", lambda contract: contract["bases"])
    prior = {
        "investigation": "widgets",
        "mode": "frozen",
        "version": 1,
        "solver": {"timeout_seconds": 10},
        "bases": {"mean": {"reading": "x"}},
    }
    current = {**prior, "version": 2, "solver": {"timeout_seconds": 9}}
    assert stream_history.common_marks(prior, current) == {
        "mean": {"late": ["reading"], "dropped": [], "earlier": 0, "claim": "mean", "added": False}
    }
    for changes in (
        {"mode": "exploratory"},
        {"investigation": "other"},
        {"version": 1},
        {"replaces": ["old"]},
    ):
        with pytest.raises(ValidationError) as exc:
            stream_history.common_marks(prior, {**current, **changes})
        assert exc.value.code == "stream_mismatch"
