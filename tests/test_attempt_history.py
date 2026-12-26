"""Adversarial histories across attempts and contract editions."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import asset, sourced, write_json
from test_declared import TWO, by_unit, every, flows, linear, opened
from test_lateness import checked, edition, study

import bettong.rules
from bettong.contracts import load_contract
from bettong.errors import BettongError
from bettong.history import History


def test_zero_attempt_then_success_have_distinct_links_and_success_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = study(tmp_path / "lab")
    with opened(lab) as run:
        lab.advance(run, "compare_readers")
        with monkeypatch.context() as patch:

            def fail(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("before the first decision")

            patch.setattr(bettong.rules, "solve_problem", fail)
            with pytest.raises(BettongError):
                lab.phase(run, "check_population")
        lab.phase(run, "check_population")
        events = lab.ledger.events()
        markers = [event for event in events if event["phase"] == "results_started"]
        terminals = [event for event in events if event["phase"] == "check_population"]
        assert len(markers) == len(terminals) == 2
        assert [event["inputs"]["results_started"] for event in terminals] == [
            marker["hash"] for marker in markers
        ]
        assert run.store.get_asset(terminals[0]["outputs"]["decided"]) == {"decided": 0}
        assert terminals[1]["status"] == "ok"
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    assert checked(lab, "session-2")["u2"]["late"] == ["late"]


def test_history_at_earlier_attempt_ignores_later_ledger_events(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab")
    with opened(lab) as run:
        lab.advance(run, "build_audit_report")
        old_contract = deepcopy(run.contract)
        old_inputs = dict(run.state.digests)
        old_report = deepcopy(asset(run, "audit")["headline"]["history"])
        old_records = deepcopy(every(run))
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    checked(lab, "session-2")
    with opened(lab, session="session-3") as run:
        history = History.at(run.store, lab.ledger.events(), old_contract, old_inputs)
        report = history.report()
        for record in old_records:
            history.inspect(report, True, record)
        assert report == old_report


def test_lower_than_largest_prior_timeout_is_late(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab")
    checked(lab)
    contract = load_contract(lab.contract_path)
    original = contract["solver"]["timeout_seconds"]
    contract["version"] += 1
    contract["solver"]["timeout_seconds"] = original + 2
    write_json(lab.contract_path, sourced(lab.root, contract))
    assert checked(lab, "session-2")["u2"]["late"] == []
    contract["version"] += 1
    contract["solver"]["timeout_seconds"] = original + 1
    write_json(lab.contract_path, sourced(lab.root, contract))
    later = checked(lab, "session-3")["u2"]
    assert later["late"] == ["half-hours"]
    assert later["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("split", [False, True], ids=["copy", "split"])
def test_one_prior_claim_cannot_be_reused_by_two_claims(tmp_path: Path, split: bool) -> None:
    lab = study(tmp_path / "lab", TWO)
    checked(lab)
    contract = load_contract(lab.contract_path)
    if split:
        claims = [linear(flows("half-hours", "1/2")), linear(flows("whole-hours", "1"), id="copy")]
    else:
        claims = [deepcopy(TWO), linear(flows("half-hours", "1/2"), flows("whole-hours", "1"), id="copy")]
    contract["version"] += 1
    contract["claims"] = claims
    contract["regression"]["expected"]["copy"] = deepcopy(contract["regression"]["expected"]["total"])
    write_json(lab.contract_path, sourced(lab.root, contract))
    with opened(lab, session="session-2") as run:
        lab.advance(run, "build_audit_report")
        records = every(run)
        original = by_unit(records, "total")["u2"]
        copied = by_unit(records, "copy")["u2"]
        history = asset(run, "audit")["headline"]["history"]
    assert original["late"] == []
    assert copied["late"] == (["whole-hours"] if split else ["half-hours", "whole-hours"])
    assert copied["verdict"] == "UNKNOWN"
    assert history["claims"]["copy"]["added_after_results"] == 2
