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


def test_swapped_claim_names_remove_the_old_contradiction_not_the_old_fit(tmp_path: Path) -> None:
    from test_declared import UNITS, make

    from bettong.canonical import canonical_json_bytes

    a = linear(flows("half", "1/2"), id="original")
    b = linear(flows("three", "3/4"), id="other")
    lab = make(tmp_path / "lab", {"u1": UNITS["u1"], "u2": UNITS["u2"]}, claims=(a, b), freeze=False)
    with opened(lab) as run:
        lab.advance(run, "check_population")
        records = every(run)
        assert by_unit(records, "original")["u2"]["verdict"] == "UNSAT"
        assert by_unit(records, "other")["u2"]["verdict"] == "SAT"
        new = deepcopy(run.contract)
        new["version"] += 1
        new["claims"][0]["id"], new["claims"][1]["id"] = "other", "original"
        pairs = [["original", "u1"], ["original", "u2"], ["other", "u1"]]
        pack = run.store.put_pack(canonical_json_bytes([*pair, True]) for pair in pairs)
        inputs = {
            **run.state.digests,
            "frame": run.store.put_asset(pairs),
            "units": run.store.put_asset({"packs": [pack]}),
        }
        history = History(run.store, lab.ledger.events(), new, inputs)
        assert history.report()["no_longer_expected"] == {"original": {"UNSAT": 1}}


def test_interleaved_lookups_read_each_claim_pack_a_bounded_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_declared import make

    from bettong.canonical import canonical_json_bytes, digest_of
    from bettong.contracts import contract_content_sha256
    from bettong.history import marker_outputs
    from bettong.store import Store

    store = Store(tmp_path / "store")
    claims = [f"claim-{i:02}" for i in range(12)]
    lab = make(
        tmp_path / "lab", claims=tuple(linear(flows("half", "1/2"), id=key) for key in claims), freeze=False
    )
    contract = load_contract(lab.contract_path)
    units = [f"u{n:03}" for n in range(100)]
    packs = [store.put_pack(canonical_json_bytes([name, unit, True]) for unit in units) for name in claims]
    reads = []
    original = store.get_pack

    def read(sha: str) -> Any:
        reads.append(sha)
        return original(sha)

    monkeypatch.setattr(store, "get_pack", read)
    inputs = {
        "frame": store.put_asset([[key, unit] for key in claims for unit in units]),
        "units": store.put_asset({"packs": packs}),
        "observations": store.put_asset({"packs": []}),
    }
    started = store.put_asset({"contract": contract, "version": "synthetic"})
    marker = {
        "hash": digest_of("attempt"),
        "phase": "results_started",
        "status": "ok",
        "inputs": {"contract": contract_content_sha256(contract)},
        "outputs": marker_outputs(contract, inputs, started),
    }
    history = History(store, [marker], {**contract, "version": 2}, inputs)
    history.prepare(units)
    assert all(history.marks(claim, unit) == ([], []) for unit in units for claim in claims)
    assert len(reads) <= 2 * len(packs)


def test_changed_description_survives_audit_storage_and_qualification(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab")
    checked(lab)
    edition(lab, linear(flows("first", "1/2"), flows("second", "3/4")))
    lab.freeze()
    with opened(lab, session="session-2") as run:
        lab.advance(run, "build_publication_candidate")
        headline = asset(run, "manifest")["headline"]
        assert headline["history"]["change_counts"]["descriptions"] == 1
        assert headline["claims"]["total"]["late_changes"] == 1


def test_removed_units_in_interleaved_frames_read_each_evidence_pack_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bettong.canonical import canonical_json_bytes, digest_of
    from bettong.contracts import contract_content_sha256
    from bettong.history import marker_outputs
    from bettong.store import Store

    lab = study(tmp_path / "lab")
    contract = load_contract(lab.contract_path)
    store = Store(tmp_path / "store")
    events = []
    evidence_packs = set()
    for i in range(4):
        units = [f"u{j:03}" for j in range(i, 90, 3)] if i < 3 else ["new"]
        frame = [["total", key] for key in units]
        pack = store.put_pack(canonical_json_bytes([*pair, True]) for pair in frame)
        inputs = {
            "frame": store.put_asset(frame),
            "units": store.put_asset({"packs": [pack]}),
            "observations": store.put_asset({"packs": []}),
        }
        if i == 3:
            break
        records = store.put_pack(
            canonical_json_bytes({"subject": {"ref": key}, "verdict": "UNSAT"}) for key in units
        )
        evidence_packs.add(records)
        index = store.put_asset({"packs": [{"claim_id": "total", "first": units[0], "sha256": records}]})
        started = store.put_asset({"contract": contract, "version": "synthetic"})
        header = {"actor": {"session_id": str(i)}, "status": "ok"}
        marker = {
            **header,
            "seq": i * 2,
            "hash": digest_of(i),
            "phase": "results_started",
            "inputs": {"contract": contract_content_sha256(contract)},
            "outputs": marker_outputs(contract, inputs, started),
        }
        events += [
            marker,
            {
                **header,
                "seq": i * 2 + 1,
                "phase": "check_population",
                "inputs": {**marker["inputs"], **inputs, "results_started": marker["hash"]},
                "outputs": {"evidence": index},
            },
        ]
    reads = []
    original = store.get_pack

    def read(sha: str) -> Any:
        if sha in evidence_packs:
            reads.append(sha)
        return original(sha)

    monkeypatch.setattr(store, "get_pack", read)
    report = History(store, events, contract, inputs).report()
    assert report["no_longer_expected"] == {"total": {"UNSAT": 90}}
    assert sorted(reads) == sorted(evidence_packs)
